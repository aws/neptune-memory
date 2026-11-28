# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read and check the test registry ``tests/registry.toml`` (R13, R12).

The registry lists every test file in the tree once, with its lane, the shard
that runs it, the shard flags that decide its task role and its harness.
Generators (lane selections, Fargate shards, the build-fleet selection) and
the per-file count gate read it through this module.

The per-file floors (``min_executed``, and ``hosted_min_executed`` for an
H/T file) of registered files are in the floors baseline next to each
registry (``tests/floors-baseline.toml``,
``edition/test/floors-baseline.internal.toml``), which a test-adding change
does not edit. A file registered in a change carries its floor in its own
entry until the next ``python tests/registry_gen.py --refresh-floors`` (per
release) moves it into the baseline; an open-decision entry (``od``) always
keeps it inline, because it moves between the registries with its block.
``load`` returns the merged view (``merge_floors``): every entry with its
floor, from exactly one of the two places. Every rule below reads the
merged view, so a floor lowered in the baseline is a drop like any other.

Discovery is a recursive walk of the whole tree, never a hand-kept list of
directories: a new test file, or one moved into a subdirectory, is found
without editing this module, and fails the inventory check until it has a
registry entry. Only data trees (``fixtures/``), caches and virtualenvs are
skipped.

Floors are append-only against the base revision (``history_problems``): a
registered file leaves the registry only with a ``[[removed]]`` record that
gives a reason, and a floor drops only with a new ``floor_reason``. A file
registered in a change gets its current collected count as its floor
(``registration_problems``). A quarantine (``[file.quarantine]``) lasts at
most ``QUARANTINE_MAX_DAYS``; the per-file count gate (``tests/count_gate.py``)
applies it, the caps and the ratchet.

Standard library plus ``jsonschema`` only. ``load`` uses ``tomllib``.
"""

import datetime
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO / "tests" / "registry.toml"
SCHEMA_PATH = REPO / "tests" / "registry.schema.json"
SCHEMA_VERSION = 1

# Shard-level flags. Every file in a shard carries the shard's values, so a
# file's task role can be derived from its own entry.
SHARD_FLAGS = ("kiro_auth", "supervisor", "needs_claude", "needs_kirocrew", "needs_neptune")
# Flags that mean the file needs a credential-bearing task. They only make
# sense on a scheduled file.
_KEY_FLAGS = ("kiro_auth", "supervisor", "needs_claude")

TEST_DIR = "test"
KIROCREW_DIR = "integrations/kirocrew/test"
TMUX_DIR = "bin/tmux"
HYDRA_DIR = "ci/hydra"
# The core suite's runner, not a suite.
RUNNER = "test/test_all.py"

# Directories whose test-named files are never tests: sample trees the tests
# read as data, caches, virtualenvs and build output. Dot-directories (.git,
# .venv, .pytest_cache ...) are skipped too.
SKIP_DIRS = frozenset({"fixtures", "__pycache__", "node_modules", "build", "dist", "venv"})

# Where the change rules look for the base revision, in order, unless
# NM_REGISTRY_BASE_FILE or NM_REGISTRY_BASE_REF is set.
BASE_REFS = ("github-oss", "origin/github-oss", "origin/main", "main")

# Lanes whose files the hosted unit-h job runs (registry_gen.HOSTED_LANES).
HOSTED_LANES = ("H", "H/T", "H/I")
# The one lane a hosted_min_executed may be recorded on: a file with a hosted
# part and a trusted part, each with its own floor (test-plan, H/T row).
SPLIT_FLOOR_LANE = "H/T"

# A quarantine lasts at most this many days, since to expires (design 5.5).
QUARANTINE_MAX_DAYS = 14

# Collection runs with no graph and no AWS identity (see count_cases).
# NM_OSS_GATE_: the private ruleset inputs decide which cases
# edition/test/test_ruleset_never_public_trusted.py collects.
_SCRUBBED_ENV = ("NEPTUNE_", "AWS_", "KIRO_API_KEY", "ANTHROPIC_", "NM_OSS_GATE_")
# A tmux assertion: a call of the suites' shared check() helper.
_TMUX_CHECK = re.compile(r"^\s*check\s")
# pytest exit codes of a clean collection: 0, and 5 "no tests collected".
_CLEAN_EXIT = (0, 5)

# A tmux file that run-tests-safe.sh sources is a helper library, not a suite.
_SOURCED = re.compile(r'^\s*source\s+.*/(test-[\w-]+\.sh)"?\s*$', re.M)

# Ids that only mean something inside one team's tracker or graph, account
# ids and internal hosts. A public registry reason must stand on its own.
_INTERNAL_PATTERNS = (
    re.compile(r"\b(?:T|I|D|EV|CN|PR|R|S|A|P|E|AN|CT|U|AG|ORG)-[0-9a-f]{8}\b"),
    re.compile(r"\bCR-\d{6,}\b"),
    re.compile(r"\b[VPD]\d{6,}\b"),
    re.compile(r"(?<!\d)\d{12}(?!\d)"),
    re.compile(r"[\w.-]*\b(?:amazon\.(?:com|dev)|a2z\.com|aws\.dev|corp\.amazon)\b", re.I),
)


class FloorsError(ValueError):
    """A floors baseline is malformed or disagrees with its registry."""


# The floors a baseline holds, one table each: path -> floor.
FLOOR_FIELDS = ("min_executed", "hosted_min_executed")
FLOORS_PATH = REPO / "tests" / "floors-baseline.toml"
FLOORS_SCHEMA_VERSION = 1
# Registry file name -> the name of its floors baseline in the same directory.
_FLOORS_NAMES = {"registry.toml": "floors-baseline.toml",
                 "registry.internal.toml": "floors-baseline.internal.toml"}


def floors_path_for(registry_path):
    """The floors baseline paired with ``registry_path``, or None when its
    name pairs with none (a fixture registry keeps its floors inline)."""
    p = Path(registry_path)
    name = _FLOORS_NAMES.get(p.name)
    return p.with_name(name) if name else None


def floors_problems(doc):
    """Shape problems of a parsed floors baseline; empty means well formed."""
    if not isinstance(doc, dict):
        return ["not a table"]
    problems = []
    extra = set(doc) - {"schema_version", *FLOOR_FIELDS}
    if extra:
        problems.append(f"unknown keys {sorted(extra)}")
    if doc.get("schema_version") != FLOORS_SCHEMA_VERSION:
        problems.append(f"schema_version must be {FLOORS_SCHEMA_VERSION}")
    for field in FLOOR_FIELDS:
        table = doc.get(field, {})
        if not isinstance(table, dict):
            problems.append(f"[{field}] must be a table of path = floor")
            continue
        for path, n in table.items():
            if type(n) is not int or n < 1:
                problems.append(f"{field} {path}: {n!r} is not a floor (an integer of at least 1)")
    return problems


def load_floors(path):
    """A parsed floors baseline, or None when ``path`` does not exist."""
    path = Path(path)
    if not path.is_file():
        return None
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def merge_floors(registry, floors, source="tests/floors-baseline.toml"):
    """``registry`` with each baseline floor set on its entry (a new document;
    neither input is modified). ``floors`` None returns ``registry``.

    Raises FloorsError when the baseline is malformed, names a path no entry
    of ``registry`` has (a removed or moved file's floor goes with it), names
    an open-decision entry (its floor stays in its block), or sets a floor the
    entry also sets inline: a floor is in exactly one place. An entry with a
    floor in neither place stays without it, which ``validate`` reports.
    """
    if floors is None:
        return registry
    problems = floors_problems(floors)
    if problems:
        raise FloorsError(f"{source}: " + "; ".join(problems))
    doc = dict(registry)
    files = [dict(e) for e in entries(registry)]
    by_path = {}
    for e in files:
        by_path.setdefault(e.get("path"), e)
    errors = []
    for field in FLOOR_FIELDS:
        for path, n in floors.get(field, {}).items():
            e = by_path.get(path)
            if e is None:
                errors.append(f"{path}: {field} in {source} but no registry entry; a removed or "
                              "moved file's floor leaves the baseline with it")
            elif "od" in e:
                errors.append(f"{path}: an open-decision entry keeps its floor in its registry "
                              f"entry (it moves with the entry), not in {source}")
            elif field in e:
                errors.append(f"{path}: {field} is in both its registry entry and {source}; "
                              "keep one (python tests/registry_gen.py --refresh-floors moves it)")
            else:
                e[field] = n
    if errors:
        raise FloorsError("\n".join(errors))
    doc["file"] = files
    return doc


def load(path=REGISTRY_PATH, floors=True):
    """Parse a registry file; with ``floors`` (the default), merged with its
    floors baseline when the tree has one (``merge_floors``)."""
    with open(path, "rb") as fh:
        doc = tomllib.load(fh)
    fp = floors_path_for(path) if floors else None
    if fp is not None:
        doc = merge_floors(doc, load_floors(fp), source=fp.name)
    return doc


def inline_floor_problems(base, head):
    """Entries of ``head`` that carry a floor inline although the ``base``
    revision registered them with that floor in the baseline.

    Both are registries without their baselines merged (``load(...,
    floors=False)``). An inline floor is only for a newly registered file
    (until the next refresh), one the base still had inline, or an
    open-decision entry; moving an existing floor back into the registry
    would bring the per-PR floor edit back.
    """
    if not base:
        return []
    known = {e["path"]: e for e in entries(base)}
    problems = []
    for e in entries(head):
        if "od" in e:
            continue
        b = known.get(e["path"]) or known.get(e.get("moved_from"))
        if b is None:
            continue
        for field in FLOOR_FIELDS:
            if field in e and field not in b:
                problems.append(f"{e['path']}: {field} moved into its registry entry; the floors "
                                "of registered files live in the floors baseline (a raise is a "
                                "--refresh-floors change)")
    return problems


def load_schema(path=SCHEMA_PATH):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _is_core_test(name):
    # test_*.py plus the _batch*_tests.py scripts.
    if not name.endswith(".py"):
        return False
    return name.startswith("test_") or (name.startswith("_batch") and name.endswith("_tests.py"))


def _tmux_suites(root):
    tmux = root / TMUX_DIR
    if not tmux.is_dir():
        return []
    runner = tmux / "run-tests-safe.sh"
    libraries = set(_SOURCED.findall(runner.read_text(encoding="utf-8"))) if runner.is_file() else set()
    return [f"{TMUX_DIR}/{p.name}" for p in tmux.glob("test-*.sh") if p.name not in libraries]


def discover_test_files(root=REPO):
    """Every test file in the tree under ``root``, as sorted repo-relative paths.

    Python test files anywhere in the tree (every test root: test/, test/ci/,
    edition/test/, ci/trusted/test/, integrations/kirocrew/test/ ...), plus
    the tmux shell suites. Data trees, caches and virtualenvs are skipped.
    """
    root = Path(root)
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        # Prune in place so os.walk never descends into a skipped tree.
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for name in filenames:
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            if _is_core_test(name) and rel != RUNNER:
                files.append(rel)
    files += _tmux_suites(root)
    return sorted(files)


def entries(registry):
    return list(registry.get("file", []))


def inventory_problems(registry, tree_files):
    """(missing, extra, duplicates): tree files with no entry, entries with no
    file, and paths listed more than once. Each list is sorted."""
    seen, dups = set(), set()
    for e in entries(registry):
        p = e.get("path")
        if p in seen:
            dups.add(p)
        seen.add(p)
    tree = set(tree_files)
    return sorted(tree - seen), sorted(seen - tree), sorted(dups)


def validate(registry, schema=None, today=None):
    """Schema errors plus the cross-entry rules a JSON schema cannot state.

    ``today`` is the date a quarantine may not start after (default: today,
    UTC). Returns a list of human-readable problems; empty means valid.
    """
    import jsonschema

    schema = load_schema() if schema is None else schema
    validator = jsonschema.Draft202012Validator(schema)
    problems = [
        f"{'/'.join(str(x) for x in err.absolute_path) or '<root>'}: {err.message}"
        for err in sorted(validator.iter_errors(registry), key=lambda e: list(e.absolute_path))
    ]
    if problems:
        return problems
    listed = {e["path"]: e for e in entries(registry)}
    root_paths = set(roots(registry))
    for r in hosted_roots(registry):
        if r not in root_paths:
            problems.append(f"[roots].hosted: {r} is not a registered root")
    for e in entries(registry):
        path = e["path"]
        via = e.get("via")
        if via is not None:
            target = listed.get(via)
            if target is None:
                problems.append(f"{path}: via {via} is not a registered file")
            elif "shard" in e and target.get("shard") != e.get("shard"):
                # A wrapped file with no shard of its own is counted in the
                # trusted lane only through its wrapper's cases.
                problems.append(f"{path}: shard must equal the shard of its via file {via}")
        if "shard" not in e and any(e[k] for k in _KEY_FLAGS):
            problems.append(f"{path}: a key flag is set but the file has no shard")
        if "disposition" in e and "shard" in e:
            problems.append(f"{path}: a disposed file must not be scheduled on a shard")
        for other in e.get("disposition", {}).get("superseded_by", []):
            if other not in listed:
                problems.append(f"{path}: superseded_by {other} is not a registered file")
        if "unscheduled" in e and "shard" in e:
            problems.append(f"{path}: an unscheduled file must not name a shard")
        moved_from = e.get("moved_from")
        if moved_from is not None and moved_from in listed:
            problems.append(f"{path}: moved_from {moved_from} is still a registered file")
        if "hosted_min_executed" in e:
            if e["lane"] != SPLIT_FLOOR_LANE:
                problems.append(f"{path}: hosted_min_executed is for lane {SPLIT_FLOOR_LANE} files, "
                                f"not lane {e['lane']}")
            if e["hosted_min_executed"] > e["min_executed"]:
                problems.append(f"{path}: hosted_min_executed {e['hosted_min_executed']} > "
                                f"min_executed {e['min_executed']}")
        if "quarantine" in e:
            problems += _quarantine_problems(e, today or _utc_today())
    seen_removed = set()
    for r in registry.get("removed", []):
        if r["path"] in listed:
            problems.append(f"{r['path']}: removed record names a registered file")
        if r["path"] in seen_removed:
            problems.append(f"{r['path']}: removed more than once")
        seen_removed.add(r["path"])
    problems += split_problems(registry)
    return problems


def hosted_floor(e):
    """The floor ``e`` is held to on the hosted unit-h lane, or None when no
    hosted lane runs it: ``hosted_min_executed`` for an H/T file that records
    one, else ``min_executed``."""
    if e["lane"] not in HOSTED_LANES:
        return None
    return e.get("hosted_min_executed", e["min_executed"])


def parse_date(text):
    """A schema ``date`` string as a ``datetime.date``; ValueError if not a real date."""
    return datetime.date.fromisoformat(text)


def _utc_today():
    return datetime.datetime.now(datetime.timezone.utc).date()


def _quarantine_problems(e, today):
    # Rules a JSON schema cannot state: real dates, at most 14 days, not
    # starting after today, no more cases than the floor, and never on a
    # dispositioned file. A future start would let a record sit unexpired for
    # years and still be within the 14-day span (review T07-1).
    path, q = e["path"], e["quarantine"]
    problems = []
    if "disposition" in e:
        problems.append(f"{path}: a dispositioned file cannot also be under quarantine")
    if len(q["cases"]) > e["min_executed"]:
        problems.append(f"{path}: quarantine names {len(q['cases'])} cases, more than min_executed "
                        f"{e['min_executed']}")
    try:
        since, expires = parse_date(q["since"]), parse_date(q["expires"])
    except ValueError as exc:
        return problems + [f"{path}: quarantine date is not a calendar date ({exc})"]
    if since > today:
        problems.append(f"{path}: quarantine starts {q['since']}, after today {today.isoformat()}; "
                        "date it from the day it is approved")
    if expires < since:
        problems.append(f"{path}: quarantine expires {q['expires']} before it starts {q['since']}")
    elif (expires - since).days > QUARANTINE_MAX_DAYS:
        problems.append(f"{path}: quarantine lasts {(expires - since).days} days, more than "
                        f"{QUARANTINE_MAX_DAYS}; renew it through a new approved PR")
    return problems


def new_entries(base, head):
    """Entries of ``head`` whose path the ``base`` registry does not list.

    An entry whose ``moved_from`` names a path of ``base`` is a move, not a
    new registration. ``base`` is None when the base revision has no registry
    yet: then every entry is new.
    """
    known = {e["path"] for e in entries(base)} if base else set()
    return [e for e in entries(head)
            if e["path"] not in known and e.get("moved_from") not in known]


def history_problems(base, head):
    """Change rules of ``head`` against the ``base`` revision's registry.

    - A file registered in ``base`` and absent from ``head`` needs a
      ``[[removed]]`` record in ``head`` with a reason. A rename is a removal
      plus a new registration.
    - A floor that drops needs a ``floor_reason`` different from the one in
      ``base``: an old reason never covers a new drop. This holds for
      ``min_executed`` and for the hosted floor (``hosted_floor``): recording
      a ``hosted_min_executed`` below what the hosted lane held the file to
      is a drop too.
    - A file registered after the baseline is marked ``baseline = "new"``.
    - A file moved to a new path (its ``head`` entry has ``moved_from`` naming
      the base path) is the same file: its floor follows the floor rule above
      under the new path, and its baseline stays the base entry's.

    Raising a floor needs no reason. ``base`` None (no registry at the base
    revision) has nothing to compare and yields no problem.
    """
    if not base:
        return []
    problems = []
    head_files = {e["path"]: e for e in entries(head)}
    moved_to = {e["moved_from"]: e for e in entries(head) if e.get("moved_from")}
    removed = {r["path"]: r for r in head.get("removed", [])}
    for b in entries(base):
        path = b["path"]
        h = head_files.get(path)
        if h is None and path in moved_to:
            h = moved_to[path]
            if h["baseline"] != b["baseline"]:
                problems.append(f"{h['path']}: moved from {path}, so baseline stays "
                                f"{b['baseline']!r}, not {h['baseline']!r}")
        if h is None:
            if path not in removed:
                problems.append(
                    f"{path}: registered in the base revision but gone; add a [[removed]] record "
                    "with a reason (a rename removes the old path and registers the new one)")
            continue
        reason = h.get("floor_reason")
        new_reason = bool(reason) and reason != b.get("floor_reason")
        if "min_executed" not in b:
            problems.append(f"{path}: the base revision's entry has no floor (is its floors "
                            "baseline missing?); the floor rules cannot compare")
            continue
        if "min_executed" not in h:
            continue  # validate reports an entry with no floor
        if h["min_executed"] < b["min_executed"] and not new_reason:
            problems.append(
                f"{h['path']}: min_executed lowered {b['min_executed']} -> {h['min_executed']} "
                "without a new floor_reason")
        hb, hh = hosted_floor(b), hosted_floor(h)
        if hb is not None and hh is not None and hh < hb and not new_reason:
            problems.append(
                f"{h['path']}: hosted floor lowered {hb} -> {hh} without a new floor_reason")
    for e in new_entries(base, head):
        if e["baseline"] != "new":
            problems.append(f"{e['path']}: registered after the baseline, so baseline must be \"new\"")
    return problems


def registration_problems(new, counts):
    """Floors of newly registered entries against their current counts.

    ``counts`` maps a path to its collected count, or None when the file failed
    to collect. A new entry's ``min_executed`` must equal its count, and the
    count must be above zero: a file that collects nothing cannot register.
    """
    problems = []
    for e in new:
        got = counts.get(e["path"])
        if got is None:
            problems.append(f"{e['path']}: failed to collect; its floor cannot be recorded")
        elif got <= 0:
            problems.append(f"{e['path']}: collects 0 cases; a registered file needs a non-zero floor")
        elif e.get("min_executed") != got:
            problems.append(f"{e['path']}: min_executed {e.get('min_executed')} != current count {got}")
    return problems


def count_cases(root, paths):
    """Current case count per path: ``pytest --collect-only`` for Python files,
    ``check`` call sites for tmux suites. None means the file failed to import
    or collect, never a silent 0.

    One pytest session per file, with no graph id and no AWS identity in the
    environment, so the count does not depend on the caller's shell.
    """
    root = Path(root)
    env = {k: v for k, v in os.environ.items() if not k.startswith(_SCRUBBED_ENV)}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    counts = {}
    for rel in paths:
        if rel.endswith(".sh"):
            text = (root / rel).read_text(encoding="utf-8")
            counts[rel] = sum(1 for line in text.splitlines() if _TMUX_CHECK.match(line))
            continue
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", rel],
            cwd=root, capture_output=True, text=True, env=env, timeout=300,
        )
        if proc.returncode not in _CLEAN_EXIT:
            counts[rel] = None
            continue
        counts[rel] = sum(1 for line in proc.stdout.splitlines()
                          if "::" in line and line.split("::", 1)[0] == rel)
    return counts


def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)


def base_registry(root=REPO, combined=False, merged=True):
    """(label, registry or None) of the base revision the change rules compare with.

    ``NM_REGISTRY_BASE_FILE`` names a registry file to use directly (merged
    with its sibling floors baseline when it has one). Otherwise the base is
    the merge base of HEAD with ``NM_REGISTRY_BASE_REF`` (or the first of
    ``BASE_REFS`` that resolves); when HEAD is that merge base (the change is
    already merged), it is HEAD's first parent, so the merge itself is
    checked. None means the base revision has no registry yet.

    ``combined`` also reads the base revision's internal registry, when it
    has one, and returns both as one document (``combine``): the internal
    tree compares both registries, so a file that moves from one to the
    other is not lost. ``merged`` (the default) merges each registry with
    its floors baseline at the same revision, when it has one
    (``merge_floors``); ``merged=False`` returns the registries as written.

    Raises RuntimeError when no base can be found: the rules then cannot run,
    and that must fail rather than pass.
    """
    root = Path(root)
    if os.environ.get("NM_REGISTRY_BASE_FILE"):
        path = os.environ["NM_REGISTRY_BASE_FILE"]
        return path, load(path, floors=merged)
    refs = [os.environ["NM_REGISTRY_BASE_REF"]] if os.environ.get("NM_REGISTRY_BASE_REF") else BASE_REFS
    head = _git(root, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise RuntimeError("not a git checkout; set NM_REGISTRY_BASE_FILE to the base registry")
    for ref in refs:
        mb = _git(root, "merge-base", "HEAD", ref)
        if mb.returncode != 0:
            continue
        base = mb.stdout.strip()
        if base == head.stdout.strip():
            parent = _git(root, "rev-parse", "HEAD^")
            if parent.returncode != 0:
                return f"{ref} (root commit)", None
            base = parent.stdout.strip()
        rel = REGISTRY_PATH.relative_to(REPO).as_posix()
        if _show_at(root, base, rel) is None:
            return f"{ref}@{base[:12]} (no registry)", None
        public = _registry_at(root, base, REGISTRY_PATH, merged)
        if not combined:
            return f"{ref}@{base[:12]}", public
        internal = None
        if _show_at(root, base, INTERNAL_REGISTRY_PATH.relative_to(REPO).as_posix()) is not None:
            internal = _registry_at(root, base, INTERNAL_REGISTRY_PATH, merged)
        return f"{ref}@{base[:12]}", combine(public, internal)
    raise RuntimeError(f"no base ref resolves (tried {list(refs)}); set NM_REGISTRY_BASE_REF "
                       "or NM_REGISTRY_BASE_FILE")


def _show_at(root, rev, rel):
    """Text of ``rel`` at ``rev``, or None when ``rev`` has no such file."""
    listed = _git(root, "ls-tree", "--name-only", rev, "--", rel)
    if listed.returncode == 0 and not listed.stdout.strip():
        return None
    shown = _git(root, "show", f"{rev}:{rel}")
    if shown.returncode != 0:
        raise RuntimeError(f"cannot read {rel} at {rev}: {shown.stderr.strip()}")
    return shown.stdout


def _registry_at(root, rev, registry_path, merged):
    """The registry at ``registry_path`` as of ``rev``, merged with that
    revision's floors baseline when ``merged`` and it has one."""
    rel = registry_path.relative_to(REPO).as_posix()
    doc = tomllib.loads(_show_at(root, rev, rel))
    fp = floors_path_for(registry_path)
    if merged and fp is not None:
        ftext = _show_at(root, rev, fp.relative_to(REPO).as_posix())
        if ftext is not None:
            doc = merge_floors(doc, tomllib.loads(ftext), source=f"{fp.name}@{rev[:12]}")
    return doc


def split_out(registry):
    """{donor path: cases split out of it}, from every entry's ``split_from``."""
    out = {}
    for e in entries(registry):
        for s in e.get("split_from", []):
            out[s["path"]] = out.get(s["path"], 0) + s["cases"]
    return out


def split_in(registry):
    """{receiver path: cases split into it}, from its own ``split_from``."""
    return {e["path"]: sum(s["cases"] for s in e.get("split_from", []))
            for e in entries(registry) if e.get("split_from")}


def split_problems(registry):
    """Problems of the ``split_from`` records; empty means consistent.

    Each donor is a registered file other than the receiver, and the
    receiver's own floor covers every case split into it, so split cases
    cannot leave the count gate between the two files.
    """
    listed = {e["path"] for e in entries(registry)}
    problems = []
    for e in entries(registry):
        received = 0
        for s in e.get("split_from", []):
            if s["path"] == e["path"] or s["path"] not in listed:
                problems.append(f"{e['path']}: split_from {s['path']} is not a registered file")
            received += s["cases"]
        if received and e.get("min_executed", 0) < received:
            problems.append(f"{e['path']}: min_executed {e.get('min_executed')} < "
                            f"{received} cases split into it")
    return problems


def baseline_problems(registry, baseline_files):
    """Compare floors with a baseline's per-file entries.

    ``baseline_files`` is a list of ``{"file", "source", "count", "floor"}``
    mappings. For each one the registry entry must have ``min_executed`` plus
    the cases split out of it (``split_out``) minus the cases split into it
    (``split_in``) at least ``floor``, a floor above zero, and ``baseline``
    equal to ``source``. The baseline floor is a lower bound: a floor raised
    above it (the ratchet) is accepted (T247). Subtracting what a baselined receiver got keeps a
    split from hiding a lost case: the split cases are counted once, on the
    donor, and the receiver must still hold its own floor.
    """
    listed = {e["path"]: e for e in entries(registry)}
    # A file moved since the baseline is found under its new path.
    listed.update({e["moved_from"]: e for e in entries(registry)
                   if e.get("moved_from") and e["moved_from"] not in listed})
    split = split_out(registry)
    got = split_in(registry)
    problems = []
    for b in baseline_files:
        e = listed.get(b["file"])
        if e is None:
            problems.append(f"{b['file']}: baselined but not in the registry")
            continue
        if e.get("min_executed", 0) <= 0:
            problems.append(f"{b['file']}: min_executed {e.get('min_executed')} is a zero floor")
        elif e["min_executed"] + split.get(e["path"], 0) - got.get(e["path"], 0) < b["floor"]:
            # Cases split into another file (split_from on the receiver) still
            # count toward this file's baseline floor; cases this file received
            # count toward the donor's, not this one's. Nothing else does.
            out, inn = split.get(e["path"], 0), got.get(e["path"], 0)
            shown = f"{e['min_executed']}"
            if out:
                shown += f" + {out} split out"
            if inn:
                shown += f" - {inn} split in"
            problems.append(f"{b['file']}: min_executed {shown} < baseline floor {b['floor']}")
        if e.get("baseline") != b["source"]:
            problems.append(f"{b['file']}: baseline {e.get('baseline')!r} != fixture source {b['source']!r}")
    return problems


def find_internal_ids(text):
    """Internal ticket, graph, review or account ids and internal hosts in ``text``."""
    hits = []
    for pat in _INTERNAL_PATTERNS:
        hits += pat.findall(text)
    return hits


# --- test roots (R13) ---------------------------------------------------------
#
# A test root is a directory that holds test files directly. Public roots are
# listed in ``tests/registry.toml [roots].paths``, internal roots in
# ``edition/test/registry.internal.toml``, which the public export does not
# carry. Roots are not recursive: a file belongs to the root that is its own
# directory, so a test in a new directory is caught until the directory is
# registered, and no file can belong to two roots. ``[roots].hosted`` names
# the public roots the hosted test-roots workflow runs whole.

INTERNAL_REGISTRY_PATH = REPO / "edition" / "test" / "registry.internal.toml"
INTERNAL_FLOORS_PATH = REPO / "edition" / "test" / "floors-baseline.internal.toml"


def roots(registry):
    """Registered roots of one registry document, in file order."""
    return list((registry or {}).get("roots", {}).get("paths", []))


def hosted_roots(registry):
    """Public roots the hosted lane runs whole."""
    return list((registry or {}).get("roots", {}).get("hosted", []))


def load_roots(public_path=REGISTRY_PATH, internal_path=INTERNAL_REGISTRY_PATH):
    """(public, internal) root lists. ``internal`` is empty when the internal
    registry is absent, as in the public export (hosted mode)."""
    public = roots(load(public_path, floors=False))
    internal = roots(load(internal_path, floors=False)) if Path(internal_path).is_file() else []
    return public, internal


def root_of(path):
    """The root a repo-relative test file belongs to: its own directory."""
    parent = Path(path).parent.as_posix()
    return "" if parent == "." else parent


def root_problems(tree_files, public, internal):
    """Root coverage problems; empty means every file is under exactly one root.

    - a root listed more than once (in one registry or across both);
    - a test file whose directory is not a registered root;
    - a registered root that holds no test file (a dead or misspelt root).
    """
    problems = []
    listed = list(public) + list(internal)
    seen = set()
    for r in listed:
        if r in seen:
            problems.append(f"root {r}: listed more than once across the registries")
        seen.add(r)
    used = set()
    for path in tree_files:
        r = root_of(path)
        if r in seen:
            used.add(r)
        else:
            problems.append(f"{path}: under no registered root ({r or '.'}); add the directory "
                            "to tests/registry.toml [roots] or edition/test/registry.internal.toml")
    for r in sorted(seen - used):
        problems.append(f"root {r}: holds no test file")
    return problems


def _glob_covers(glob, root):
    # A root is internal when an edition/PATHS glob covers files inside it.
    import fnmatch
    glob = glob.rstrip("/")
    return fnmatch.fnmatchcase(root + "/x", glob) or fnmatch.fnmatchcase(root, glob)


def internal_root_problems(public, internal, internal_globs=()):
    """Public roots that are internal: listed in the internal registry, or
    covered by an ``edition/PATHS`` glob."""
    problems = []
    internal = set(internal)
    for r in public:
        if r in internal:
            problems.append(f"public root {r} is also an internal root")
        elif any(_glob_covers(g, r) for g in internal_globs):
            problems.append(f"public root {r} is an internal path (edition/PATHS)")
    return problems


_ROOT_PATH = re.compile(r"^[\w.-]+(/[\w.-]+)*$")


def load_internal(path=INTERNAL_REGISTRY_PATH, floors=True):
    """The internal registry document (merged with its floors baseline, as
    ``load``), or None when it is absent (the public export, hosted mode)."""
    return load(path, floors=floors) if Path(path).is_file() else None


def od_entry_paths(root=REPO):
    """Paths the internal registry under ``root`` lists with ``od``: files under
    a public root that an open decision keeps out of the public export. Empty
    when the internal registry is absent (the public export)."""
    internal = load_internal(Path(root) / INTERNAL_REGISTRY_PATH.relative_to(REPO), floors=False)
    return {e["path"] for e in entries(internal or {}) if "od" in e}


def public_view(public, internal, placement):
    """(public, internal) registry documents with every open-decision entry
    on the side ``placement`` names.

    ``placement`` maps each path an open decision governs to ``(od, public)``
    (``tests/registry_gen.od_placement`` derives it from ``ci/sync/od_params``
    in the internal tree; this module never imports it, so the public export
    needs no internal path). A governed entry the answer makes public is
    listed in the public registry without ``od``; one it keeps internal is
    listed in the internal registry with ``od`` naming the decision. Every
    other entry, column and record is kept as is (``split_from``,
    ``moved_from`` and floors move with their entry), and moved entries go
    after the target registry's own entries. Neither input is modified.
    """
    pub = {k: v for k, v in (public or {}).items() if k != "file"}
    intl = {k: v for k, v in (internal or {}).items() if k != "file"}
    pub_files, int_files, to_pub, to_int = [], [], [], []
    for source, doc in (("public", public), ("internal", internal)):
        for e in entries(doc or {}):
            side = placement.get(e["path"])
            if side is None:
                (pub_files if source == "public" else int_files).append(dict(e))
                continue
            od, is_public = side
            moved = {k: v for k, v in e.items() if k != "od"}
            if is_public:
                (pub_files if source == "public" else to_pub).append(moved)
            else:
                # od goes right after path, as in the committed internal registry.
                tagged = {"path": moved.pop("path"), "od": od, **moved}
                (int_files if source == "internal" else to_int).append(tagged)
    pub["file"] = pub_files + to_pub
    intl["file"] = int_files + to_int
    return pub, (intl if internal is not None or to_int else None)


def combine(public, internal):
    """One registry document of the public registry plus the internal one.

    Roots are both lists (public first), ``[roots].hosted`` stays the public
    registry's, file entries and ``[[removed]]`` records are concatenated.
    ``internal`` None returns a copy of ``public``. The result validates
    against the public schema, so ``validate``, the inventory and the count
    gate read the internal tree through it unchanged.
    """
    doc = {k: v for k, v in (public or {}).items() if k not in ("roots", "file", "removed")}
    pub_roots = (public or {}).get("roots", {})
    doc["roots"] = {"paths": roots(public) + roots(internal)}
    if "hosted" in pub_roots:
        doc["roots"]["hosted"] = list(pub_roots["hosted"])
    # internal is None in the public export (hosted mode): no internal entries.
    doc["file"] = entries(public or {}) + entries(internal or {})
    removed = list((public or {}).get("removed", [])) + list((internal or {}).get("removed", []))
    if removed:
        doc["removed"] = removed
    return doc


def load_combined(root=REPO):
    """Both registries under ``root`` as one document (``combine``); the
    public registry alone when the internal one is absent."""
    root = Path(root)
    public = load(root / REGISTRY_PATH.relative_to(REPO))
    internal = load_internal(root / INTERNAL_REGISTRY_PATH.relative_to(REPO))
    return combine(public, internal)


#: Lanes an internal registry entry may have: internal edition only.
INTERNAL_LANES = ("I",)

#: Open owner decisions (design §4 OD table) whose default answer keeps paths
#: internal. An internal entry naming one (``od``) is a file under a public
#: root that is not exported until the decision is answered.
OPEN_DECISIONS = ("OD-7", "OD-8", "OD-9")


def validate_internal(doc):
    """Problems of ``edition/test/registry.internal.toml``; empty means valid.

    It holds ``schema_version``, ``[roots].paths`` (non-empty, unique,
    repo-relative directories) and the internal test files: ``[[file]]``
    entries in the public registry's entry format, each lane I and under an
    internal root, or carrying ``od`` (an open decision keeps the file
    internal; any root, any lane), plus ``[[removed]]`` records. Entry columns are checked by
    the schema through ``validate(combine(public, internal))``.
    """
    problems = []
    extra = set(doc) - {"schema_version", "roots", "file", "removed"}
    if extra:
        problems.append(f"unknown keys: {sorted(extra)}")
    if doc.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema_version must be {SCHEMA_VERSION}")
    r = doc.get("roots")
    if not isinstance(r, dict) or set(r) != {"paths"}:
        problems.append("[roots] must hold exactly one key, paths")
        return problems
    paths = r["paths"]
    if not isinstance(paths, list) or not paths:
        problems.append("[roots].paths must be a non-empty list")
        return problems
    if len(set(paths)) != len(paths):
        problems.append("[roots].paths lists a root more than once")
    for p in paths:
        if not isinstance(p, str) or not _ROOT_PATH.match(p):
            problems.append(f"[roots].paths: {p!r} is not a repo-relative directory")
    internal_roots = set(p for p in paths if isinstance(p, str))
    files = doc.get("file", [])
    if not isinstance(files, list):
        return problems + ["[[file]] must be an array of tables"]
    for e in files:
        path = e.get("path") if isinstance(e, dict) else None
        if not isinstance(path, str):
            problems.append(f"[[file]] entry without a path: {e!r}")
            continue
        if "od" in e:
            # A file an open decision keeps internal by default: it may sit
            # under a public root and keeps the lane it gets once answered public.
            if e["od"] not in OPEN_DECISIONS:
                problems.append(f"{path}: od {e['od']!r} is not an open decision "
                                f"({', '.join(OPEN_DECISIONS)})")
            continue
        if root_of(path) not in internal_roots:
            problems.append(f"{path}: not under an internal root; a public file belongs in "
                            "tests/registry.toml")
        if e.get("lane") not in INTERNAL_LANES:
            problems.append(f"{path}: lane {e.get('lane')!r}; an internal entry is lane "
                            f"{' or '.join(INTERNAL_LANES)}")
    return problems
