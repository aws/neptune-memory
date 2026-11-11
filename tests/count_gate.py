#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-file count gate (R13, R12; design 5.5 and 7.4).

Compares each registered file's executed count in a run with its
``min_executed`` floor (the merged registry: ``tests/floors-baseline.toml``,
or the file's own entry until the next refresh; ``registry_lib.load``). A total that grows is never
accepted on its own, because one file's growth can hide another's loss. A file
may execute fewer cases than its floor only under:

- a recorded disposition (``[file.disposition]``: superseded or parked), or
- an unexpired, CODEOWNER-approved quarantine (``[file.quarantine]``), which
  allows at most ``len(cases)`` fewer. An expired quarantine counts as a loss.

At most 1% of floor cases and at most 3 files may be under an unexpired
quarantine at once; above either cap the gate fails.

The change rules against the base revision (a registered file leaves only
with a ``[[removed]]`` reason, a floor drops only with a new
``floor_reason``) are ``registry_lib.history_problems``; the gate applies them
rather than restating them.

A file whose count exceeds its floor is a ratchet candidate: ``ratchet_diff``
returns the exact ``tests/floors-baseline.toml`` diff that raises each such
floor to the observed count. The poster puts it in the standing ratchet
issue; the per-release ``python tests/registry_gen.py --refresh-floors
--counts ...`` applies it (or a maintainer applies the diff). Growth is never
required of a PR. A file whose floor is still in its registry entry (registered
since the last refresh) is left out of the diff: the refresh moves it first.

Usage::

    tests/count_gate.py --counts counts.json [--registry tests/registry.toml]
        [--floors tests/floors-baseline.toml] [--shard ID] [--hosted]
        [--today YYYY-MM-DD] [--ratchet-diff out.diff] [--no-base]

``counts.json`` maps a repo-relative path to its executed count, or null when
the file failed to collect. Exit 0 pass, 1 gate failure, 2 usage error.
"""

import argparse
import dataclasses
import datetime
import difflib
import json
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests import registry_lib  # noqa: E402
else:
    from . import registry_lib

# Quarantine caps (design 5.5): at most 1% of cases and 3 files at once.
QUARANTINE_CASE_PERCENT = 1
QUARANTINE_MAX_FILES = 3

_FLOOR_LINE = re.compile(r'^"([^"]+)" = (\d+)\s*$')
_TABLE_LINE = re.compile(r"^\[(min_executed|hosted_min_executed)\]\s*$")
FLOORS_FILE = "tests/floors-baseline.toml"


@dataclasses.dataclass
class GateResult:
    problems: list
    warnings: list
    # path -> (floor, executed) for files that executed more than their floor.
    ratchet: dict
    # path -> the registry key that floor is (min_executed, or
    # hosted_min_executed for an H/T file in a hosted run); a path not
    # listed is min_executed.
    ratchet_fields: dict = dataclasses.field(default_factory=dict)

    @property
    def ok(self):
        return not self.problems


def _active(q, today):
    # Active from since to expires, both inclusive: a quarantine still covers
    # its last day, and one that has not started covers nothing (review T07-1).
    return registry_lib.parse_date(q["since"]) <= today <= registry_lib.parse_date(q["expires"])


def _valid_count(n):
    # bool is an int subclass; a JSON true is not a count.
    return isinstance(n, int) and not isinstance(n, bool) and n >= 0


def gate(registry, counts, *, base=None, today=None, shard=None, files=None, hosted=False):
    """Check one run's executed ``counts`` against ``registry``.

    ``counts`` maps path -> executed count (None: failed to collect).
    ``base`` is the base revision's registry for the change rules (None skips
    them). ``today`` decides quarantine expiry (default: today, UTC).
    ``shard`` restricts the floors checked to that shard's files, and
    ``files`` (a set of paths) to those files, as the hosted unit-h job does
    for one registry root (T56); a file in scope with no count is still a
    loss. ``hosted`` holds each file to its hosted floor (an H/T file's
    ``hosted_min_executed`` when it records one) instead of ``min_executed``,
    as the hosted unit-h job does. The quarantine caps are always
    registry-wide.
    """
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    problems = list(registry_lib.validate(registry, today=today))
    if problems:
        return GateResult(problems, [], {})
    problems += registry_lib.history_problems(base, registry)
    warnings, ratchet, fields = new_disposition_warnings(base, registry), {}, {}
    scope = None if files is None else set(files)
    files = registry_lib.entries(registry)
    listed = {e["path"] for e in files}

    for path in sorted(set(counts) - listed):
        problems.append(f"{path}: executed in this run but has no registry entry; register it")

    for e in files:
        path, floor, field = e["path"], e["min_executed"], "min_executed"
        if hosted and "hosted_min_executed" in e:
            floor, field = e["hosted_min_executed"], "hosted_min_executed"
        if shard is not None and e.get("shard") != shard:
            continue
        if scope is not None and path not in scope:
            continue
        if "disposition" in e:
            continue
        if path not in counts:
            problems.append(f"{path}: no executed count in this run (floor {floor}); a file that "
                            "did not run is a loss")
            continue
        got = counts[path]
        if got is None:
            problems.append(f"{path}: failed to collect (floor {floor}); counted as a loss")
            continue
        if not _valid_count(got):
            problems.append(f"{path}: executed count {got!r} is not a non-negative integer")
            continue
        if got > floor:
            ratchet[path] = (floor, got)
            if field != "min_executed":
                fields[path] = field
            warnings.append(f"{path}: executed {got} > floor {floor} by {got - floor}; "
                            f"the next refresh (registry_gen.py --refresh-floors) can "
                            f"raise {field}")
            continue
        if got == floor:
            continue
        q = e.get("quarantine")
        if q is None:
            problems.append(f"{path}: executed {got} < {field} {floor} with no disposition "
                            "or quarantine")
        elif registry_lib.parse_date(q["since"]) > today:
            problems.append(f"{path}: executed {got} < {field} {floor}; its quarantine "
                            f"starts {q['since']}, so the drop counts as a loss")
        elif not _active(q, today):
            problems.append(f"{path}: executed {got} < {field} {floor}; its quarantine "
                            f"expired {q['expires']}, so the drop counts as a loss")
        elif floor - got > len(q["cases"]):
            problems.append(f"{path}: executed {got} < {field} {floor}; the quarantine covers "
                            f"{len(q['cases'])} case(s), the drop is {floor - got}")
        else:
            warnings.append(f"{path}: executed {got} < floor {floor}, covered by a quarantine "
                            f"until {q['expires']}")

    problems += cap_problems(registry, today)
    return GateResult(problems, warnings, ratchet, fields)


def new_disposition_warnings(base, registry):
    """Warnings for each disposition that is new or changed versus ``base``.

    A disposition takes a file out of the floor check entirely, so one that
    arrives in a change is surfaced for review rather than passing unseen
    (wave-3 follow-up F6). No ``base``: nothing to compare, no warning.
    """
    if base is None:
        return []
    before = {e["path"]: e.get("disposition") for e in registry_lib.entries(base)}
    warnings = []
    for e in registry_lib.entries(registry):
        d = e.get("disposition")
        if d is None or before.get(e["path"]) == d:
            continue
        what = "changed" if before.get(e["path"]) is not None else "new"
        warnings.append(f"{e['path']}: disposition {d.get('kind')!r} is {what} versus the base "
                        "revision; its floor is not checked, so review it")
    return warnings


def cap_problems(registry, today):
    """Problems if unexpired quarantines exceed 1% of floor cases or 3 files."""
    files = registry_lib.entries(registry)
    total = sum(e["min_executed"] for e in files)
    active = [e for e in files if "quarantine" in e and _active(e["quarantine"], today)]
    cases = sum(len(e["quarantine"]["cases"]) for e in active)
    problems = []
    if cases * 100 > total * QUARANTINE_CASE_PERCENT:
        problems.append(f"{cases} quarantined cases exceed the cap of {QUARANTINE_CASE_PERCENT}% "
                        f"of {total} floor cases")
    if len(active) > QUARANTINE_MAX_FILES:
        problems.append(f"{len(active)} files are quarantined; the cap is {QUARANTINE_MAX_FILES} files")
    return problems


def apply_ratchet(text, ratchet, fields=None):
    """``text`` (a floors baseline) with each ratchet path's floor raised.

    ``ratchet`` maps path -> (floor, executed). Only that path's line in its
    ``[min_executed]`` table changes, or in the table ``fields`` names for
    the path (``GateResult.ratchet_fields``: ``hosted_min_executed`` for an
    H/T file in a hosted run). Raises ValueError for a path with no line
    there, a floor that does not match the text, or a lowering.
    """
    fields = fields or {}
    lines = text.splitlines(keepends=True)
    pending = dict(ratchet)
    table = None
    for i, line in enumerate(lines):
        stripped = line.rstrip("\n")
        m = _TABLE_LINE.match(stripped)
        if m:
            table = m.group(1)
            continue
        if stripped.startswith("["):
            table = None
            continue
        m = _FLOOR_LINE.match(stripped)
        if m and m.group(1) in pending and table == fields.get(m.group(1), "min_executed"):
            path = m.group(1)
            old, new = pending.pop(path)
            if int(m.group(2)) != old:
                raise ValueError(f"{path}: floor in the text is {m.group(2)}, expected {old}")
            if new <= old:
                raise ValueError(f"{path}: a ratchet only raises a floor ({old} -> {new})")
            lines[i] = f'"{path}" = {new}\n'
    if pending:
        raise ValueError(f"no floor line in the floors baseline for: {sorted(pending)}")
    return "".join(lines)


def ratchet_diff(text, ratchet, path=FLOORS_FILE, fields=None):
    """The exact unified diff raising each ratchet floor; "" when nothing grew."""
    if not ratchet:
        return ""
    new = apply_ratchet(text, ratchet, fields)
    return "".join(difflib.unified_diff(
        text.splitlines(keepends=True), new.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}"))


def baselined(ratchet, fields, floors):
    """(in the baseline, inline) split of ``ratchet``: the paths whose floor
    the parsed floors baseline ``floors`` holds, and the rest (registered
    since the last refresh, floor still in the registry entry)."""
    floors = floors or {}
    fields = fields or {}
    inside, inline = {}, {}
    for path, pair in ratchet.items():
        table = floors.get(fields.get(path, "min_executed"), {})
        (inside if path in table else inline)[path] = pair
    return inside, inline


def main(argv=None):
    ap = argparse.ArgumentParser(description="Per-file count gate against tests/registry.toml.")
    ap.add_argument("--counts", required=True, help="JSON map of path -> executed count (null: failed)")
    ap.add_argument("--registry", default=str(registry_lib.REGISTRY_PATH))
    ap.add_argument("--floors", help="floors baseline (default: the registry's sibling "
                                     "floors-baseline.toml, when present)")
    ap.add_argument("--shard", help="check only this shard's files")
    ap.add_argument("--hosted", action="store_true",
                    help="hold H/T files to hosted_min_executed (the hosted unit-h floors)")
    ap.add_argument("--today", help="date for quarantine expiry, YYYY-MM-DD (default: today UTC)")
    ap.add_argument("--ratchet-diff", help="write the floor-raising registry diff to this file")
    ap.add_argument("--no-base", action="store_true",
                    help="skip the change rules against the base revision")
    args = ap.parse_args(argv)
    try:
        today = registry_lib.parse_date(args.today) if args.today else None
        counts = json.loads(Path(args.counts).read_text(encoding="utf-8"))
        if not isinstance(counts, dict):
            raise ValueError("counts must be a JSON object")
        floors_path = Path(args.floors) if args.floors else registry_lib.floors_path_for(args.registry)
        floors_text = (floors_path.read_text(encoding="utf-8")
                       if floors_path is not None and floors_path.is_file() else "")
        floors = registry_lib.load_floors(floors_path) if floors_text else None
        registry = registry_lib.merge_floors(registry_lib.load(args.registry, floors=False), floors,
                                             source=floors_path.name if floors else "")
    except (OSError, ValueError) as exc:
        print(f"count gate: {exc}", file=sys.stderr)
        return 2
    base = None
    if not args.no_base:
        try:
            _label, base = registry_lib.base_registry(Path(args.registry).resolve().parents[1])
        except RuntimeError as exc:
            # The change rules must run; no base is a failure, not a pass.
            print(f"count gate: {exc}", file=sys.stderr)
            return 2
    result = gate(registry, counts, base=base, today=today, shard=args.shard,
                  hosted=args.hosted)
    for w in result.warnings:
        print(f"warning: {w}")
    for p in result.problems:
        print(f"FAIL: {p}")
    if args.ratchet_diff:
        inside, inline = baselined(result.ratchet, result.ratchet_fields, floors)
        for path in sorted(inline):
            print(f"note: {path}: its floor is still in its registry entry; the next "
                  "--refresh-floors moves and raises it")
        try:
            diff = ratchet_diff(floors_text, inside, fields=result.ratchet_fields)
        except ValueError as exc:
            # The baseline has no canonical ``"path" = N`` line to raise: a
            # usage error, reported without a traceback (F6).
            print(f"count gate: cannot write the ratchet diff: {exc}", file=sys.stderr)
            return 2
        Path(args.ratchet_diff).write_text(diff, encoding="utf-8")
    print("count gate: " + ("PASS" if result.ok else f"FAIL ({len(result.problems)} problem(s))"))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
