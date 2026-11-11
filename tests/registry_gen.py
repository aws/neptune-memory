# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Generate lane selections from the test registry (R13, R20; design 5.5).

``tests/registry.toml`` (plus, in the internal tree, the file entries of
``edition/test/registry.internal.toml``) is the one source of which test file
runs where. This module turns it into the files the lanes read:

- the hosted ``unit-h`` matrix and the hosted files of each public root
  (``unit_h_matrix``). It is generated when a check reads it (the unit-h job,
  the hosted workflow policies) and never committed, and it holds no floor:
  the count gate takes the floors from the merged registry.
- ``tests/generated/trusted_shards.json``: the trusted-lane shard lists (shard
  id, flags, the ``task_role`` derived from the flags by ``task_role``, public
  files). ``nm-suite.json`` carries no role.
- ``ci/fargate/nm-suite.json`` (internal tree only): the Fargate suite. Its
  ``shards`` array is generated; everything else (suite name, description,
  excluded list, the ``config`` infra block with ``kirocrew_ref``) is copied
  from ``ci/fargate/nm-suite.infra.json``, which is never generated.

Two modes:

- ``hosted`` reads only ``tests/registry.toml`` and writes only the public
  output. The public export has no internal path, so a GitHub check can
  run it as is.
- ``internal`` also reads ``edition/test/registry.internal.toml`` and
  ``ci/fargate/nm-suite.infra.json`` and writes ``nm-suite.json`` as well.

What the registry says and the infra file does not: which shard runs a file,
the shard's flags (every file of a shard carries the same values) and the
file's lane. What the infra file says and the registry does not: shard order,
names, timeouts, the key order of each shard object, and the order of files
inside a shard (``shard_layout``). Membership always comes from the registry:
a file registered on a shard is emitted even when the layout does not name it
(it goes after the files the layout orders), so a registry entry appended by
another change regenerates without a layout edit, and no registered file can
be dropped. A layout naming a file that is not on that shard, a shard with no
layout entry, or a layout shard with no file is an error, never a silent drop.

The generator never reads ``nm-suite.json`` as an input: delete its ``shards``
array and the output is the same. It reads the committed file only as a guard
(``unshard_problems``): a registry file the committed suite runs on a shard
that now has no ``shard``, no ``disposition`` and no ``unscheduled`` reason is
an error, so deleting an entry's ``shard =`` line cannot silently drop the file
on ``--write``.

Floors (``--refresh-floors``): the per-file floors of registered files live in
the floors baseline next to each registry (``tests/floors-baseline.toml``,
``edition/test/floors-baseline.internal.toml`` in internal mode). A refresh,
run per release by a maintainer, moves each inline floor of a newly
registered file into its baseline (an open-decision entry keeps its floor in
its block, which moves between the registries), and with ``--counts`` /
``--hosted-counts`` (``path -> executed`` maps, as the count gate reads)
raises each floor to its observed count. It never lowers a floor: a count
below its floor is reported and left. A count for a file no registry lists,
or an inline floor not in the canonical ``min_executed = N`` form, refuses
the whole refresh and writes nothing.

Usage::

    python tests/registry_gen.py [--mode hosted|internal] [--check | --write]
                                 [--od OD-n=value ...]
    python tests/registry_gen.py [--mode ...] --refresh-floors
                                 [--counts counts.json] [--hosted-counts hosted.json]

``--check`` (the default) exits 1 and prints a diff when a committed output
differs from what the inputs generate. ``--mode`` defaults to ``internal``
when the internal registry is present and ``hosted`` otherwise.

Internal mode also places the entries of test files an open owner decision
governs (``ci/sync/od_params.py``): in ``tests/registry.toml`` when the
answer makes the file public, else in the internal registry with ``od``. The
committed od_params value is the only source of that placement in a
checkout. ``--od`` gives another answer for a dry run and is refused when
``--root`` is a git checkout: the public export regenerates the registries
with it in its scratch copy, never in the repo. ``NM_OD_*`` is not read.

Standard library only (``tomllib``). ``tests/registry_lib.py`` is read-only
here: new helpers live in this module.
"""

import argparse
import ast
import configparser
import difflib
import json
import re
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

PUBLIC_REGISTRY = "tests/registry.toml"
INTERNAL_REGISTRY = "edition/test/registry.internal.toml"
INFRA = "ci/fargate/nm-suite.infra.json"
SUITE = "ci/fargate/nm-suite.json"
TRUSTED_SHARDS = "tests/generated/trusted_shards.json"
PUBLIC_FLOORS = "tests/floors-baseline.toml"
INTERNAL_FLOORS = "edition/test/floors-baseline.internal.toml"

HOSTED_OUTPUTS = (TRUSTED_SHARDS,)
INTERNAL_OUTPUTS = (SUITE,)

OUTPUT_SCHEMA_VERSION = 1

# Same values as registry_lib.SHARD_FLAGS (kept here so hosted mode imports
# nothing beyond this file).
SHARD_FLAGS = ("kiro_auth", "supervisor", "needs_claude", "needs_kirocrew", "needs_neptune")

# Trusted-lane task roles (design 5.5, 5.6). The role of a shard is derived
# from its flags, never declared, so a registry edit cannot name a role.
ROLE_KIRO = "nm-ci-kiro"      # reads the model key; KiroCrew HEAD never installed
ROLE_CLAUDE = "nm-ci-claude"  # Bedrock Claude; never the Kiro key (R15a)
ROLE_TEST = "nm-ci-test"
KEY_FLAGS = ("kiro_auth", "supervisor")

# Lanes whose files the hosted unit-h job runs: hosted, and the hosted part of
# a split file. H? files join once proven (R10c); T and I never run hosted.
HOSTED_LANES = ("H", "H/T", "H/I")
# Lanes whose files the trusted lane may run. I files are internal only.
TRUSTED_LANES = ("H", "H?", "H/T", "T", "H/I")

UNIT_H_OS = ("ubuntu-latest",)
UNIT_H_PYTHON = ("3.12",)

# Key order of a generated shard object when its layout has no key_order.
# needs_neptune is always written (false included); the other flags only when
# true; the timeouts only when the layout sets them.
DEFAULT_KEY_ORDER = (
    "id", "name", "needs_claude", "needs_neptune", "needs_kirocrew", "supervisor",
    "kiro_auth", "tests", "timeout_seconds", "expected_seconds",
)
ALWAYS_WRITTEN_FLAGS = ("needs_neptune",)
LAYOUT_KEYS = {"id", "name", "order", "key_order", "timeout_seconds", "expected_seconds"}
INFRA_KEYS = ("suite", "description", "excluded", "config")

# Registered roots that the package build does not collect, and why.
# Every registered root is either a setup.cfg testpath or listed here.
FLEET_SKIPPED_ROOTS = {
    "bin/tmux": "shell suites need tmux and run through test/test_tmux_shell.py",
    "integrations/kirocrew/test": "needs a KiroCrew checkout; runs through test/test_kirocrew_suite.py",
    "test/ci": "policy tests run on the hosted lane and Fargate shard nm-shard-14",
    "test/edition_contract": "contract suite runs on the hosted lane and Fargate shard nm-shard-14",
    "ci/hydra": "the Fargate lane launcher; it starts shards, so it never runs inside a build",
    "ci/trusted/test": "trusted-lane tests run on Fargate shard nm-shard-15",
    "edition/oss_gate/test": "gate tests run on Fargate shard nm-shard-15",
    "edition/test": "internal edition tests run on Fargate shard nm-shard-14",
}
# Files test/conftest.py always lets the build fleet collect. An edition adds
# its own (FLEET_EDITION_FILE ``always``, read by test/conftest.py too); the
# public tree has no such file.
FLEET_ALWAYS = ("conftest.py",)
FLEET_EDITION_FILE = Path("edition") / "test_fleet.toml"


class GeneratorError(ValueError):
    """The inputs cannot generate a consistent output."""


# --- inputs -------------------------------------------------------------------


def _load_toml(path):
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def _load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def root_of(path):
    """The root a repo-relative test file belongs to: its own directory."""
    parent = Path(path).parent.as_posix()
    return "" if parent == "." else parent


def _roots(doc):
    return list((doc or {}).get("roots", {}).get("paths", []))


def combined_entries(public, internal=None):
    """File entries of both registries, public first, each path once.

    Raises GeneratorError when a path is listed twice (in one registry or
    across both), or when an internal entry names a file outside the internal
    roots without ``od``: an internal entry never names a public file.
    """
    internal_roots = set(_roots(internal))
    out, seen = [], set()
    problems = []
    for source, doc in (("public", public), ("internal", internal)):
        for e in (doc or {}).get("file", []):
            path = e["path"]
            if path in seen:
                problems.append(f"{path}: listed more than once across the registries")
                continue
            # An internal entry with ``od`` is a file an open decision keeps
            # internal under a public root (registry_lib.validate_internal).
            if source == "internal" and root_of(path) not in internal_roots and "od" not in e:
                problems.append(f"{path}: an internal registry entry names a public file")
            seen.add(path)
            out.append(e)
    if problems:
        raise GeneratorError("\n".join(problems))
    return out


def suite_key(path):
    """How nm-suite.json names a test file: bare name under test/, else the path."""
    return path[len("test/"):] if root_of(path) == "test" else path


# --- Fargate suite (internal) -------------------------------------------------


def _shard_members(entries):
    """{shard id: [entries run directly on it]} in registry order."""
    members = {}
    for e in entries:
        if e.get("shard") and not e.get("via"):
            members.setdefault(e["shard"], []).append(e)
    return members


def _shard_flags(shard_id, members):
    flags = {}
    for f in SHARD_FLAGS:
        values = {bool(e[f]) for e in members}
        if len(values) != 1:
            odd = sorted(e["path"] for e in members if e[f])
            raise GeneratorError(f"{shard_id}: files disagree on {f} (set on {odd})")
        flags[f] = values.pop()
    return flags


def _ordered_tests(layout, members):
    shard_id = layout["id"]
    keys = [suite_key(e["path"]) for e in members]
    order = layout.get("order", "registry")
    if order == "sorted":
        return sorted(keys)
    if order == "registry":
        return keys
    if not isinstance(order, list):
        raise GeneratorError(f"{shard_id}: order must be \"sorted\", \"registry\" or a list of files")
    present = set(keys)
    stale = [t for t in order if t not in present]
    if stale:
        raise GeneratorError(f"{shard_id}: shard_layout orders files the registry does not put on "
                             f"this shard: {stale}")
    if len(set(order)) != len(order):
        raise GeneratorError(f"{shard_id}: shard_layout order lists a file twice")
    listed = set(order)
    # Files registered on the shard after the layout was written go last, in
    # registry order: membership is the registry's, never the layout's.
    return list(order) + [k for k in keys if k not in listed]


def generate_shards(entries, layout):
    """The ``shards`` array of nm-suite.json from registry entries and the layout."""
    members = _shard_members(entries)
    ids = [s.get("id") for s in layout]
    problems = []
    if len(set(ids)) != len(ids):
        problems.append("shard_layout lists a shard id twice")
    for sid in members:
        if sid not in ids:
            problems.append(f"{sid}: registered on files but has no shard_layout entry in {INFRA}")
    for s in layout:
        extra = set(s) - LAYOUT_KEYS
        if extra:
            problems.append(f"{s.get('id')}: unknown shard_layout keys {sorted(extra)}")
        if "id" not in s or "name" not in s:
            problems.append(f"shard_layout entry {s}: needs id and name")
        elif s["id"] not in members:
            problems.append(f"{s['id']}: in shard_layout but no registered file runs on it")
    if problems:
        raise GeneratorError("\n".join(problems))
    shards = []
    for s in layout:
        sid = s["id"]
        flags = _shard_flags(sid, members[sid])
        values = {"id": sid, "name": s["name"], "tests": _ordered_tests(s, members[sid])}
        for f in SHARD_FLAGS:
            if flags[f] or f in ALWAYS_WRITTEN_FLAGS:
                values[f] = flags[f]
        for k in ("timeout_seconds", "expected_seconds"):
            if k in s:
                values[k] = s[k]
        key_order = s.get("key_order", DEFAULT_KEY_ORDER)
        missing = [k for k in values if k not in key_order]
        if missing:
            raise GeneratorError(f"{sid}: key_order does not place {missing}")
        shards.append({k: values[k] for k in key_order if k in values})
    return shards


def generate_suite(entries, infra):
    """Full nm-suite.json: the infra file's blocks plus the generated shards."""
    missing = [k for k in INFRA_KEYS if k not in infra]
    if missing:
        raise GeneratorError(f"{INFRA}: missing {missing}")
    shards = generate_shards(entries, infra.get("shard_layout", []))
    suite = {}
    for k in INFRA_KEYS:
        suite[k] = infra[k]
    suite["description"] = infra["description"].format(shard_count=len(shards))
    suite["shards"] = shards
    return suite


def unshard_problems(entries, committed):
    """Files the committed suite runs on a shard that the registry no longer
    schedules and does not say why (no disposition, no unscheduled reason).

    ``committed`` is the parsed committed nm-suite.json, or None when there is
    none. Only the membership of its ``shards`` is read; nothing from it reaches
    the output.
    """
    committed_keys = {t for s in (committed or {}).get("shards", []) for t in s.get("tests", [])}
    return [f"{e['path']}: nm-suite.json runs it on a shard, but its registry entry has no "
            f"shard and no disposition or unscheduled reason; restore the shard or say why "
            f"it no longer runs"
            for e in entries
            if suite_key(e["path"]) in committed_keys and not e.get("shard")
            and "disposition" not in e and "unscheduled" not in e]


# --- public outputs -----------------------------------------------------------


def unit_h_matrix(public):
    """The hosted unit-h matrix: one job per public root with hosted files."""
    public_roots = _roots(public)
    groups = {}
    for e in (public or {}).get("file", []):
        r = root_of(e["path"])
        if e["lane"] not in HOSTED_LANES or r not in public_roots:
            continue
        # No floor: the count gate reads each file's hosted floor from the
        # merged registry (registry_lib.hosted_floor), so a raised floor does
        # not change the matrix.
        item = {"path": e["path"]}
        if e.get("via"):
            item["via"] = e["via"]
        groups.setdefault(r, []).append(item)
    names = [r for r in public_roots if r in groups]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "generated_from": PUBLIC_REGISTRY,
        "matrix": {"os": list(UNIT_H_OS), "python": list(UNIT_H_PYTHON), "group": names},
        "groups": {r: groups[r] for r in names},
    }


def task_role(flags):
    """The trusted-lane task role a shard with ``flags`` runs under.

    ``kiro_auth`` or ``supervisor`` -> nm-ci-kiro, ``needs_claude`` ->
    nm-ci-claude, else nm-ci-test (design 5.5). Two combinations have no
    correct role and raise GeneratorError instead of picking one: a key flag
    with ``needs_kirocrew`` (nm-ci-kiro never gets KiroCrew HEAD, T13) and a
    key flag with ``needs_claude`` (nm-ci-claude never reads the Kiro key and
    nm-ci-kiro has no Bedrock Claude). Split such a shard.
    """
    missing = [f for f in SHARD_FLAGS if f not in flags]
    if missing:
        raise GeneratorError(f"task_role: flags missing {missing}")
    key = [f for f in KEY_FLAGS if flags[f]]
    if key and flags["needs_kirocrew"]:
        raise GeneratorError(f"needs_kirocrew with {', '.join(key)}: the key-holding role "
                             f"{ROLE_KIRO} never installs KiroCrew HEAD; split the shard")
    if key and flags["needs_claude"]:
        raise GeneratorError(f"needs_claude with {', '.join(key)}: {ROLE_CLAUDE} never reads "
                             f"the Kiro key and {ROLE_KIRO} has no Bedrock Claude; split the shard")
    if key:
        return ROLE_KIRO
    if flags["needs_claude"]:
        return ROLE_CLAUDE
    return ROLE_TEST


def trusted_shards(public):
    """Trusted-lane shard lists from the public registry: per shard its flags,
    its derived ``task_role``, the files it runs directly and the files it runs
    through a wrapper."""
    public_roots = set(_roots(public))
    shards = {}
    for e in (public or {}).get("file", []):
        sid = e.get("shard")
        if not sid or e["lane"] not in TRUSTED_LANES or root_of(e["path"]) not in public_roots:
            continue
        s = shards.setdefault(sid, {"id": sid, "flags": None, "files": [], "wrapped": []})
        flags = {f: bool(e[f]) for f in SHARD_FLAGS}
        if s["flags"] is None:
            s["flags"] = flags
        elif s["flags"] != flags:
            odd = [f for f in SHARD_FLAGS if s["flags"][f] != flags[f]]
            raise GeneratorError(f"{sid}: files disagree on {', '.join(odd)} ({e['path']})")
        (s["wrapped"] if e.get("via") else s["files"]).append(e["path"])
    out = []
    for sid in sorted(shards):
        s = shards[sid]
        try:
            role = task_role(s["flags"])
        except GeneratorError as exc:
            raise GeneratorError(f"{sid}: {exc}") from None
        item = {"id": sid, **s["flags"], "task_role": role, "files": s["files"]}
        if s["wrapped"]:
            item["wrapped"] = s["wrapped"]
        out.append(item)
    return {"schema_version": OUTPUT_SCHEMA_VERSION, "generated_from": PUBLIC_REGISTRY, "shards": out}


# --- Build-fleet selection (internal) ----------------------------------------------


def _assigned_literal(tree, name):
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name
                                                for t in node.targets):
            return ast.literal_eval(node.value)
    raise GeneratorError(f"{name} not found")


def fleet_edition_always(root=REPO):
    """File names the edition's FLEET_EDITION_FILE lets the fleet always
    collect; () when the tree has no such file (the public tree)."""
    path = Path(root) / FLEET_EDITION_FILE
    if not path.is_file():
        return ()
    always = tomllib.loads(path.read_text("utf-8")).get("always", [])
    if not isinstance(always, list) or not all(
            isinstance(n, str) and n and "/" not in n for n in always):
        raise GeneratorError(f"{FLEET_EDITION_FILE}: always must be a list of file names")
    return tuple(always)


def fleet_selection(root=REPO):
    """What the package build collects, derived from the registry.

    ``testpaths`` from setup.cfg; under ``test/`` the fleet collects the suites
    test/test_all.py tags PYTEST minus test/conftest.py's FLEET_UNSAFE_PYTEST,
    plus the files conftest always allows (FLEET_ALWAYS and the edition's
    fleet_edition_always). Read statically: nothing is imported. Returns
    ``{"testpaths", "skipped_roots", "files"}``.
    """
    root = Path(root)
    cfg = configparser.ConfigParser()
    cfg.read(root / "setup.cfg", encoding="utf-8")
    testpaths = cfg.get("tool:pytest", "testpaths", fallback="").split()
    suites = _assigned_literal(ast.parse((root / "test" / "test_all.py").read_text("utf-8")), "SUITES")
    unsafe = _assigned_literal(ast.parse((root / "test" / "conftest.py").read_text("utf-8")),
                               "FLEET_UNSAFE_PYTEST")
    fleet = {s for s, _d, env in suites if env == "PYTEST"} - set(unsafe)
    fleet |= set(FLEET_ALWAYS) | set(fleet_edition_always(root))
    files = []
    for tp in testpaths:
        if tp != "test":
            raise GeneratorError(f"setup.cfg testpath {tp}: only test/ has a fleet filter "
                                 "(test/conftest.py); add one before adding the root")
        files += [f"test/{p.name}" for p in (root / "test").glob("test_*.py") if p.name in fleet]
    return {"testpaths": testpaths, "skipped_roots": dict(FLEET_SKIPPED_ROOTS),
            "files": sorted(files)}


# --- open-decision placement (internal) ---------------------------------------
#
# A test file under a public root that an open owner decision governs
# (ci/sync/od_params.py) is listed in the public registry when its answer is
# public, else in the internal registry with ``od``. The committed od_params
# value is the only source of that placement in a checkout: internal mode
# --check fails when a registry disagrees with it, and --write moves the
# entries, so answering a decision is the od_params edit plus the regenerated
# registries. Another answer (``--od``) is a dry run for the public export
# and is refused in a checkout: it is only regenerated in a scratch tree that
# has no .git (the export's copy). NM_OD_* in the environment is never read
# here; the export passes it as --od.


def _od_modules(root=REPO):
    """(od_params, paths) for the tree at ``root``, or None when it has no
    ci/sync/od_params.py. That is the public export, whose internal mode
    only ever runs on a synthetic tree (test/ci/test_generated_up_to_date.py):
    with no decision parameters there is nothing to place. Hosted mode never
    gets here.

    ``od_params`` is the decision data, so it is loaded by path from
    ``root`` (a scratch export tree may carry other answers than this
    generator's tree; review wave6-1a L1). ``paths`` supplies only the glob
    matcher: this tree's when it has one, else ``root``'s.
    """
    import importlib.util

    root = Path(root)
    od_file = root / "ci" / "sync" / "od_params.py"
    if not od_file.is_file():
        return None
    spec = importlib.util.spec_from_file_location(
        f"_nm_od_params_{abs(hash(str(od_file.resolve())))}", od_file)
    od_params = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(od_params)
    tooling = REPO if (REPO / "ci" / "sync" / "paths.py").is_file() else root
    if str(tooling) not in sys.path:
        sys.path.insert(0, str(tooling))
    from ci.sync import paths
    return od_params, paths


def _moving_globs(od_params, od):
    """Globs whose side differs between the answers of ``od``: the paths it governs."""
    sides = [od_params.od_globs({od: a}) for a in od_params.ALLOWED[od]]
    moving = set()
    for (i1, p1), (i2, p2) in zip(sides, sides[1:]):
        moving |= (set(i1) ^ set(i2)) | (set(p1) ^ set(p2))
    return sorted(moving)


def od_placement(paths, values=None, root=REPO):
    """{path: (od, public)} for each of ``paths`` an open decision governs.

    ``public`` is whether od_params puts the path on the public side under
    ``values`` (missing decisions take the committed default). A path two
    decisions govern is an error: its side would depend on the order of
    evaluation.
    """
    modules = _od_modules(root)
    if modules is None:
        if values:
            raise GeneratorError("--od needs ci/sync/od_params.py, which this tree does not have")
        return {}
    od_params, globs = modules
    resolved = od_params.resolve(values)
    _, public_globs = od_params.od_globs(resolved)
    moving = {od: _moving_globs(od_params, od) for od in od_params.ALLOWED}
    out, problems = {}, []
    for path in paths:
        owners = [od for od, gs in moving.items() if globs.matching(path, gs)]
        if len(owners) > 1:
            problems.append(f"{path}: governed by more than one open decision {owners}")
        elif owners:
            out[path] = (owners[0], bool(globs.matching(path, public_globs)))
    if problems:
        raise GeneratorError("\n".join(problems))
    return out


def _non_default(values, root=REPO):
    if not values:
        return {}
    modules = _od_modules(root)
    if modules is None:
        raise GeneratorError("--od needs ci/sync/od_params.py, which this tree does not have")
    od_params, _ = modules
    resolved = od_params.resolve(values)
    return {od: v for od, v in resolved.items() if v != od_params.DEFAULTS[od]}


_BLOCK_START = ("[[file]]", "[[removed]]")


def _is_comment_or_blank(line):
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _blocks(text):
    """(head, [block text]) of a registry file: each block starts at a
    ``[[file]]`` or ``[[removed]]`` line and runs to the next one.

    Comment lines right before a block's start line belong to that block,
    not the one before it: a comment that introduces an entry moves with
    the entry (review wave6-1a L2). Blank lines stay where they are; the
    writer normalises the spacing between blocks.
    """
    head, blocks = [], []
    for line in text.splitlines(True):
        if line.rstrip("\n") in _BLOCK_START:
            prev = blocks[-1] if blocks else head
            run = []
            while prev and _is_comment_or_blank(prev[-1]):
                run.insert(0, prev.pop())
            # Keep the blank lines before the first comment where they were.
            while run and not run[0].strip():
                prev.append(run.pop(0))
            # The head's own comments stay in the head unless they sit
            # directly on the first block with no blank line between.
            blocks.append(run + [line])
        elif blocks:
            blocks[-1].append(line)
        else:
            head.append(line)
    return "".join(head), ["".join(b) for b in blocks]


def _start_line(block):
    """The ``[[file]]`` / ``[[removed]]`` line of a block (after any
    leading comments)."""
    for line in block.splitlines():
        if not _is_comment_or_blank(line):
            return line.strip()
    return ""


def _block_path(block):
    if _start_line(block) != "[[file]]":
        return None
    doc = tomllib.loads(block.replace("[[file]]", "", 1))
    return doc.get("path")


def _set_od(block, od):
    """``block`` with its od line removed (``od`` None) or set after path."""
    lines = [ln for ln in block.splitlines(True) if not ln.startswith("od = ")]
    if od is not None:
        at = next(i for i, ln in enumerate(lines) if ln.startswith("path = ")) + 1
        lines.insert(at, f'od = "{od}"\n')
    return "".join(lines)


def _join(head, blocks):
    # One blank line between blocks and after the head, one newline at the
    # end: the committed registries' layout, so a move and its reverse give
    # back the same bytes.
    parts = [b.rstrip("\n") + "\n" for b in blocks]
    return head.rstrip("\n") + "\n\n" + "\n".join(parts) if parts else head


def place_registry_texts(public_text, internal_text, placement):
    """The two registry files with every governed entry moved to its side.

    The text form of ``registry_lib.public_view``: blocks move verbatim
    (comments, column order, ``split_from``), an entry moved to the public
    registry loses its ``od`` line and one moved (or kept) internal carries
    ``od`` naming its decision. Moved blocks go after the target's own. A
    placement that moves nothing returns both texts unchanged.
    """
    pub_head, pub_blocks = _blocks(public_text)
    int_head, int_blocks = _blocks(internal_text)
    keep_pub, keep_int, to_pub, to_int = [], [], [], []
    for source, blocks in (("public", pub_blocks), ("internal", int_blocks)):
        for b in blocks:
            side = placement.get(_block_path(b))
            if side is None:
                (keep_pub if source == "public" else keep_int).append(b)
                continue
            od, is_public = side
            if is_public:
                (keep_pub if source == "public" else to_pub).append(
                    b if source == "public" and "\nod = " not in b else _set_od(b, None))
            else:
                tagged = b if f'\nod = "{od}"\n' in b else _set_od(b, od)
                (keep_int if source == "internal" else to_int).append(tagged)
    if not to_pub and keep_pub == pub_blocks:
        new_pub = public_text
    else:
        new_pub = _join(pub_head, keep_pub + to_pub)
    if not to_int and keep_int == int_blocks:
        new_int = internal_text
    else:
        new_int = _join(int_head, keep_int + to_int)
    return new_pub, new_int


# --- floors baseline (refresh) -----------------------------------------------

FLOOR_FIELDS = ("min_executed", "hosted_min_executed")
_FLOOR_LINE = re.compile(r"^(min_executed|hosted_min_executed) = (\d+)\n?$")
_FLOORS_HEADER = """\
# Per-file floors of the count gate (R13, R12; design 5.5 "One registry"):
# path = the fewest cases each file of {registry} must execute
# (min_executed), and the hosted part's floor of an H/T file
# (hosted_min_executed). Written by `python tests/registry_gen.py
# --refresh-floors`, run per release; a hand edit is checked like any floor change.
#
# A test-adding change does not edit this file. A newly registered file keeps
# min_executed (its collected count) in its own registry entry until the next
# refresh moves it here; a file that grows is reported, not required. The
# refresh only raises floors. A floor lowered here is a drop: it needs
# a new floor_reason on the file's registry entry, or a recorded disposition
# (tests/registry_lib.py history_problems). A removed or moved file's line
# leaves with its entry. Checks: tests/registry_lib.py (merge_floors).
"""
_FLOORS_OF = {PUBLIC_FLOORS: PUBLIC_REGISTRY, INTERNAL_FLOORS: INTERNAL_REGISTRY}


def render_floors(rel, floors):
    """Committed text of the floors baseline ``rel`` holding ``floors``
    (``{field: {path: floor}}``): sorted, one ``"path" = N`` line per file."""
    text = _FLOORS_HEADER.format(registry=_FLOORS_OF[rel]) + "\nschema_version = 1\n"
    for field in FLOOR_FIELDS:
        table = floors.get(field) or {}
        if not table:
            continue
        text += f"\n[{field}]\n"
        for path in sorted(table):
            if '"' in path or "\\" in path:
                raise GeneratorError(f"{path}: cannot be written as a floors key")
            text += f'"{path}" = {table[path]}\n'
    return text


def _read_floors(path):
    if not path.is_file():
        return {f: {} for f in FLOOR_FIELDS}
    doc = _load_toml(path)
    extra = set(doc) - {"schema_version", *FLOOR_FIELDS}
    if doc.get("schema_version") != 1 or extra:
        raise GeneratorError(f"{path.name}: schema_version must be 1 and no other key "
                             f"({sorted(extra)})")
    out = {}
    for f in FLOOR_FIELDS:
        table = doc.get(f, {})
        if not isinstance(table, dict) or not all(type(n) is int and n >= 1 for n in table.values()):
            raise GeneratorError(f"{path.name}: [{f}] must map paths to floors of at least 1")
        out[f] = dict(table)
    return out


def _counts(values, what):
    out = {}
    for path, n in (values or {}).items():
        if n is not None and (type(n) is not int or n < 0):
            raise GeneratorError(f"{what} {path}: {n!r} is not a count")
        out[path] = n
    return out


def refresh_floors(root=REPO, mode="internal", counts=None, hosted_counts=None, notes=None):
    """{repo-relative path: text} of each registry and floors baseline after a
    refresh (see the module docstring); the outputs equal the inputs when
    there is nothing to move or raise. ``notes`` (a list) receives one line
    per count that was below its floor or failed, and was left.

    Raises GeneratorError, writing nothing, for a count of a file no
    registry of ``mode`` lists, a count for a floor the file does not have,
    a non-canonical inline floor, or a floor in both places.
    """
    root = Path(root)
    notes = [] if notes is None else notes
    pending = {"min_executed": _counts(counts, "--counts"),
               "hosted_min_executed": _counts(hosted_counts, "--hosted-counts")}
    pairs = [(PUBLIC_REGISTRY, PUBLIC_FLOORS)]
    if mode == "internal":
        pairs.append((INTERNAL_REGISTRY, INTERNAL_FLOORS))
    elif mode != "hosted":
        raise GeneratorError(f"unknown mode {mode!r}")
    out, problems, floor_of = {}, [], {}

    def raised(path, field, have):
        # The floor after the counts: never lower than ``have``.
        if path not in pending[field]:
            return have
        got = pending[field].pop(path)
        if got is None:
            notes.append(f"{path}: {field} count missing (failed to collect); floor {have} kept")
        elif got < have:
            notes.append(f"{path}: executed {got} < {field} {have}; a refresh never lowers a floor")
        return max(have, got or 0)

    for reg_rel, fl_rel in pairs:
        text = (root / reg_rel).read_text(encoding="utf-8")
        floors = _read_floors(root / fl_rel)
        head, blocks = _blocks(text)
        if head + "".join(blocks) != text:
            raise GeneratorError(f"{reg_rel}: cannot split into entry blocks")
        new_blocks = []
        for b in blocks:
            path = _block_path(b)
            if path is None:
                new_blocks.append(b)
                continue
            entry = tomllib.loads(b.replace("[[file]]", "", 1))
            is_od = "od" in entry
            kept, inline = [], {}
            for ln in b.splitlines(True):
                m = _FLOOR_LINE.match(ln)
                if m:
                    field, have = m.group(1), int(m.group(2))
                    if is_od:
                        kept.append(f"{field} = {raised(path, field, have)}\n")
                        floor_of[(path, field)] = int(kept[-1].split("= ")[1])
                    else:
                        inline[field] = have
                    continue
                kept.append(ln)
            rest = tomllib.loads("".join(kept).replace("[[file]]", "", 1))
            odd = [f for f in FLOOR_FIELDS if f in rest and not is_od]
            if odd:
                problems.append(f"{path}: {', '.join(odd)} is not written as `{odd[0]} = N`; "
                                "write it in that form and refresh again")
            for field, have in inline.items():
                if path in floors[field]:
                    problems.append(f"{path}: {field} is in both its registry entry and {fl_rel}")
                floors[field][path] = have
            if not is_od:
                for field in FLOOR_FIELDS:
                    if path in floors[field]:
                        floors[field][path] = raised(path, field, floors[field][path])
                        floor_of[(path, field)] = floors[field][path]
            new_blocks.append("".join(kept))
        out[reg_rel] = head + "".join(new_blocks)
        out[fl_rel] = render_floors(fl_rel, floors)
    for field, left in pending.items():
        for path in sorted(left):
            problems.append(f"{path}: a {field} count, but no registered file of {mode} mode has "
                            f"that floor")
    for (path, field), n in floor_of.items():
        if field == "hosted_min_executed" and n > floor_of.get((path, "min_executed"), n):
            problems.append(f"{path}: hosted_min_executed {n} > min_executed "
                            f"{floor_of[(path, 'min_executed')]}")
    if problems:
        raise GeneratorError("\n".join(problems))
    return out


# --- outputs ------------------------------------------------------------------


def render(obj):
    """Committed form of a generated JSON file (the existing nm-suite.json style)."""
    return json.dumps(obj, indent=2) + "\n"


def outputs(root=REPO, mode="internal", od_values=None):
    """{repo-relative path: text} of every output ``mode`` generates.

    Internal mode also returns both registry files with the open-decision
    entries placed for ``od_values`` (the committed od_params value when
    None), and generates the JSON outputs from the placed registries. An
    answer other than the committed one is refused when ``root`` is a git
    checkout: it is a dry run for a scratch tree, never a repo edit.
    """
    root = Path(root)
    flipped = _non_default(od_values, root) if mode == "internal" else {}
    if mode == "hosted" and od_values:
        raise GeneratorError("--od needs internal mode: hosted mode has no internal registry "
                             "to place entries from")
    if flipped and (root / ".git").exists():
        raise GeneratorError(f"{_fmt_od(flipped)} differs from the committed ci/sync/od_params.py "
                             f"value; a checkout's registries follow the committed value. Run it "
                             f"in a scratch tree without .git (the export's copy), or answer the "
                             f"decision by editing od_params.py")
    public_text = (root / PUBLIC_REGISTRY).read_text(encoding="utf-8")
    placed = {}
    if mode == "internal":
        internal_text = (root / INTERNAL_REGISTRY).read_text(encoding="utf-8")
        listed = [e["path"] for e in (tomllib.loads(public_text).get("file", [])
                                      + tomllib.loads(internal_text).get("file", []))]
        public_text, internal_text = place_registry_texts(
            public_text, internal_text, od_placement(listed, od_values, root))
        placed = {PUBLIC_REGISTRY: public_text, INTERNAL_REGISTRY: internal_text}
    public = tomllib.loads(public_text)
    out = {
        TRUSTED_SHARDS: render(trusted_shards(public)),
    }
    if mode == "internal":
        internal = tomllib.loads(internal_text)
        entries = combined_entries(public, internal)
        suite_path = root / SUITE
        committed = None
        if suite_path.is_file():
            try:
                committed = _load_json(suite_path)
            except json.JSONDecodeError:
                committed = None  # unreadable: --check reports it as drift
        problems = unshard_problems(entries, committed)
        if problems:
            raise GeneratorError("\n".join(problems))
        out[SUITE] = render(generate_suite(entries, _load_json(root / INFRA)))
        out.update(placed)
    elif mode != "hosted":
        raise GeneratorError(f"unknown mode {mode!r}")
    return out


def _fmt_od(values):
    return ", ".join(f"{od}={v}" for od, v in sorted(values.items()))


def default_mode(root=REPO):
    return "internal" if (Path(root) / INTERNAL_REGISTRY).is_file() else "hosted"


def drift(root=REPO, mode="internal", od_values=None):
    """Unified diffs of committed outputs that differ from the generated ones."""
    root = Path(root)
    diffs = []
    for rel, want in outputs(root, mode, od_values).items():
        path = root / rel
        have = path.read_text(encoding="utf-8") if path.is_file() else ""
        if have != want:
            diffs.append("".join(difflib.unified_diff(
                have.splitlines(True), want.splitlines(True), f"a/{rel}", f"b/{rel}")))
    return diffs


def _parse_od(items):
    values = {}
    for item in items or []:
        od, sep, value = item.partition("=")
        if not sep:
            raise GeneratorError(f"--od {item!r}: expected OD-n=value")
        values[od.strip()] = value.strip()
    return values


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=str(REPO))
    ap.add_argument("--mode", choices=("hosted", "internal"))
    ap.add_argument("--od", action="append", metavar="OD-n=value",
                    help="place open-decision entries for this answer (internal mode, scratch "
                         "tree without .git only); repeatable")
    act = ap.add_mutually_exclusive_group()
    act.add_argument("--check", action="store_true", help="fail on drift (default)")
    act.add_argument("--write", action="store_true", help="write the outputs")
    act.add_argument("--refresh-floors", action="store_true",
                     help="move new files' floors into the floors baseline and raise grown "
                          "floors (per release; never lowers one)")
    ap.add_argument("--counts", help="with --refresh-floors: JSON path -> executed count "
                                     "(raises min_executed)")
    ap.add_argument("--hosted-counts", help="with --refresh-floors: JSON path -> hosted executed "
                                            "count (raises hosted_min_executed)")
    args = ap.parse_args(argv)
    root = Path(args.root)
    mode = args.mode or default_mode(root)
    if (args.counts or args.hosted_counts) and not args.refresh_floors:
        ap.error("--counts and --hosted-counts need --refresh-floors")
    try:
        if args.refresh_floors:
            notes = []
            loaded = [json.loads(Path(p).read_text(encoding="utf-8")) if p else None
                      for p in (args.counts, args.hosted_counts)]
            if not all(c is None or isinstance(c, dict) for c in loaded):
                raise GeneratorError("a counts file must be a JSON object of path -> count")
            texts = refresh_floors(root, mode, *loaded, notes=notes)
            for rel, text in texts.items():
                path = root / rel
                if not path.is_file() or path.read_text(encoding="utf-8") != text:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8")
            for n in notes:
                print(f"registry_gen: {n}", file=sys.stderr)
            return 0
        od_values = _parse_od(args.od) or None
        if args.write:
            for rel, text in outputs(root, mode, od_values).items():
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            return 0
        diffs = drift(root, mode, od_values)
    except (GeneratorError, ValueError, OSError) as exc:
        print(f"registry_gen: {exc}", file=sys.stderr)
        return 2
    if diffs:
        sys.stdout.write("".join(diffs))
        print(f"registry_gen: generated outputs are stale ({mode} mode); run "
              f"python tests/registry_gen.py --mode {mode} --write", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
