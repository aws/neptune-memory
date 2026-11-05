#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Harness parity over per-case count reports (R11, R20, R27; design 7.6).

Open question for the T67/T72 producers and the owners (wave 4 review H1):
every report must name the same *public* commit, so this check cannot run
inside the merge-group ``trusted`` check. It is meant to run where a tier-3
report exists, on the vendoring CR, over reports that all tested the
vendored ``Upstream-Commit``: H and trusted on that merge-group commit, tier 3
on its vendored tree, and the nightly only when it ran on that same ``main``
SHA. Under ``T_ON_QUEUE=smoke`` this needs a nightly on the vendored commit,
so the vendoring bot would have to end its range at the last nightly's SHA;
during a budget pause (``nm/nightly-paused``) no such nightly exists and the
check fails closed, which blocks vendoring until the nightly resumes. Whether
that is the intended trade-off, and whether a tree-id match should replace
the commit match, is not settled by design 7.6 or T67.

Parity is per tree, not per job:

- Side ``github`` is the GitHub tree: the union of the H, trusted and nightly
  reports.
- Side ``tier3`` is the tier-3 Fargate run.

The check fails when:

1. any of the four harnesses (``kirocrew``, ``tmux``, ``kiro-cli``,
   ``claude-code``) has 0 executed cases on either side;
2. the trusted lane itself has 0 executed cases for one of them (R11e);
3. a file's executed case-id sets differ between the sides beyond what the
   registry records (see below);
4. a report is malformed: wrong schema, side, lane or mode; a file that is
   not registered; a harness tag outside the registry enum or different from
   the file's registry entry; a case id that does not belong to its file; a
   key the schema does not list; two reports for the same lane; reports
   naming different public commits.

With a smoke trusted run (``T_ON_QUEUE=smoke``) the nightly report stands in
for the trusted lane, both for the trusted-lane check and in the GitHub union;
the smoke subset is never compared with a full tier-3 run. A smoke trusted
report without a nightly report fails.

Allowed differences come from the registry, never from a report:

- a file with a ``[file.disposition]`` (superseded or parked) is not compared;
- a lane ``I`` file runs only in the internal edition, so it is not compared,
  and it must not appear in any GitHub report;
- a lane ``H/I`` file may run extra internal cases on tier 3, but every case
  the GitHub side runs must also run on tier 3.

Quarantined cases still run on the nightly (design 5.5), so a quarantine does
not excuse a parity difference.

A registered file that no report names on either side is not flagged here:
the per-file count gate (``tests/count_gate.py``, design 7.4) catches a file
that stops running.

Report schema (``nm-harness-parity-report/1``), one JSON object per run::

    {"schema": "nm-harness-parity-report/1",
     "side": "github" | "tier3",
     "lane": "H" | "trusted" | "nightly"      (github) | "fargate" (tier3),
     "mode": "full" | "smoke"                 (smoke only for trusted),
     "commit": "<40 lowercase hex: the public commit whose tree was tested>",
     "run": "<run id, a non-empty string>",
     "files": [{"path": "<repo-relative>", "harness": "<tag>",
                "case_ids": ["<path>::<case>", ...]}, ...]}

No other key is accepted, at the top level or per file. ``commit`` is the
public (GitHub) commit: H and trusted report the merge-group SHA, the nightly
the ``main`` SHA it resolved, and tier 3 its ``Upstream-Commit``, never the
internal commit id (which lives in its ``run`` record).

``case_ids`` lists executed cases only. The producers (the trusted lane, the
nightly, tier 3) come with their own tasks; this module is the comparator.

Usage::

    tests/harness_parity.py --report a.json --report b.json ...
        [--registry tests/registry.toml]

Exit 0 pass, 1 parity failure, 2 usage error (unreadable or invalid
registry, unreadable or non-JSON report).
"""

import argparse
import dataclasses
import json
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests import registry_lib  # noqa: E402
else:
    from . import registry_lib

SCHEMA = "nm-harness-parity-report/1"
# The four harnesses parity is measured over; "none" is a valid registry tag
# but is not one of them.
HARNESSES = ("kirocrew", "tmux", "kiro-cli", "claude-code")
HARNESS_TAGS = HARNESSES + ("none",)
LANES = {"github": ("H", "trusted", "nightly"), "tier3": ("fargate",)}
MODES = ("full", "smoke")
REPORT_KEYS = frozenset({"schema", "side", "lane", "mode", "commit", "run", "files"})
FILE_KEYS = frozenset({"path", "harness", "case_ids"})
SHA_RE = re.compile(r"[0-9a-f]{40}")


@dataclasses.dataclass
class ParityResult:
    problems: list
    # Which GitHub report the trusted-lane check used: "trusted", "nightly",
    # or None when neither was usable.
    trusted_source: object = None
    lane_source: object = None

    @property
    def ok(self):
        return not self.problems


def _name(rep):
    """A report's run id for messages, or a placeholder when it has none."""
    run = rep.get("run")
    return run if isinstance(run, str) and run else "<no run id>"


def _header_problems(rep):
    """Problems with a report's top-level fields; empty when usable."""
    if not isinstance(rep, dict):
        return ["report <not an object>: not a JSON object"]
    name = _name(rep)
    out = []
    run = rep.get("run")
    if not isinstance(run, str) or not run:
        out.append(f"report {name}: run id is not a non-empty string")
    unknown = sorted(set(rep) - REPORT_KEYS)
    if unknown:
        out.append(f"report {name}: unknown key(s) {', '.join(unknown)}")
    if rep.get("schema") != SCHEMA:
        out.append(f"report {name}: schema is {rep.get('schema')!r}, expected {SCHEMA!r}")
    side, lane, mode = rep.get("side"), rep.get("lane"), rep.get("mode")
    if side not in LANES:
        out.append(f"report {name}: unknown side {side!r}")
    elif lane not in LANES[side]:
        out.append(f"report {name}: lane {lane!r} is not a {side} lane")
    if mode not in MODES:
        out.append(f"report {name}: unknown mode {mode!r}")
    elif mode == "smoke" and not (side == "github" and lane == "trusted"):
        out.append(f"report {name}: only the trusted lane runs in smoke mode")
    commit = rep.get("commit")
    if not isinstance(commit, str) or not SHA_RE.fullmatch(commit):
        out.append(f"report {name}: commit {commit!r} is not a 40-character lowercase hex SHA")
    if not isinstance(rep.get("files"), list):
        out.append(f"report {name}: files is not a list")
    return out


def _file_cases(rep, registered, problems):
    """Map path -> set of case ids for one report, recording any problems.

    The harness tag of each file is checked against the registry here; the
    rest of the module takes tags only from the registry.
    """
    name = _name(rep)
    out = {}
    for f in rep["files"]:
        if not isinstance(f, dict) or not isinstance(f.get("path"), str):
            problems.append(f"report {name}: file entry without a path")
            continue
        path = f["path"]
        unknown = sorted(set(f) - FILE_KEYS)
        if unknown:
            problems.append(f"report {name}: {path} has unknown key(s) {', '.join(unknown)}")
        if path in out:
            problems.append(f"report {name}: {path} listed more than once")
            continue
        entry = registered.get(path)
        tag = f.get("harness")
        if entry is None:
            problems.append(f"report {name}: {path} is not registered")
        if tag not in HARNESS_TAGS:
            problems.append(f"report {name}: {path} has unknown harness tag {tag!r}")
        elif entry is not None and tag != entry["harness"]:
            problems.append(
                f"report {name}: {path} tagged {tag!r} but the registry says {entry['harness']!r}")
        if rep.get("side") == "github" and entry is not None and entry["lane"] == "I":
            problems.append(f"report {name}: {path} is lane I (internal only) but appears on GitHub")
        ids = f.get("case_ids")
        if not isinstance(ids, list) or not all(isinstance(c, str) for c in ids):
            problems.append(f"report {name}: {path} case_ids is not a list of strings")
            ids = []
        cases = set()
        for c in ids:
            if not c.startswith(path + "::") or c == path + "::":
                problems.append(f"report {name}: case {c} does not belong to {path}")
            elif c in cases:
                problems.append(f"report {name}: case {c} listed more than once")
            else:
                cases.add(c)
        out[path] = cases
    return out


def _union(maps):
    out = {}
    for m in maps:
        for path, cases in m.items():
            out.setdefault(path, set()).update(cases)
    return out


def _harness_counts(cases_by_path, registered):
    counts = dict.fromkeys(HARNESSES, 0)
    for path, cases in cases_by_path.items():
        entry = registered.get(path)
        if entry is not None and entry["harness"] in counts:
            counts[entry["harness"]] += len(cases)
    return counts


def _compare(github, tier3, registered):
    """Case-set differences between the sides beyond registry allowances."""
    out = []
    for path in sorted(set(github) | set(tier3)):
        entry = registered.get(path)
        if entry is None or "disposition" in entry or entry["lane"] == "I":
            # Unregistered files are reported per report; dispositioned and
            # internal-only files are allowed to differ.
            continue
        gh, t3 = github.get(path, set()), tier3.get(path, set())
        for c in sorted(gh - t3):
            out.append(f"{path}: {c} runs on github but not on tier3")
        if entry["lane"] == "H/I":
            # Tier 3 may run the file's internal cases on top.
            continue
        for c in sorted(t3 - gh):
            out.append(f"{path}: {c} runs on tier3 but not on github")
    return out


def check(registry, reports):
    """Run every parity rule over ``reports`` (a list of parsed report dicts)."""
    registered = {e["path"]: e for e in registry_lib.entries(registry)}
    problems = []
    usable = []
    for rep in reports:
        hp = _header_problems(rep)
        problems.extend(hp)
        if not hp:
            usable.append(rep)

    by_lane = {}
    for rep in usable:
        key = (rep["side"], rep["lane"])
        if key in by_lane:
            problems.append(f"more than one {rep['side']} {rep['lane']} report")
            continue
        by_lane[key] = rep

    # One public tree per comparison: tier 3 reports its Upstream-Commit, so
    # an internal commit id never appears here (see the module docstring).
    commits = {rep["commit"] for rep in by_lane.values()}
    if len(commits) > 1:
        named = ", ".join(f"{side}/{lane}={rep['commit']}" for (side, lane), rep in sorted(by_lane.items()))
        problems.append(f"reports name different public commits: {named}")

    cases = {key: _file_cases(rep, registered, problems) for key, rep in by_lane.items()}

    trusted = by_lane.get(("github", "trusted"))
    nightly = ("github", "nightly") in by_lane
    lane_source = None
    github_keys = [("github", "H"), ("github", "nightly")]
    if trusted is not None and trusted["mode"] == "smoke":
        # Smoke runs only a subset: parity and R11e use the nightly instead,
        # and the subset is left out of the union so it cannot hide a gap.
        if nightly:
            lane_source = "nightly"
        else:
            problems.append("trusted report is smoke mode and there is no nightly report to use instead")
    elif trusted is not None:
        lane_source = "trusted"
        github_keys.append(("github", "trusted"))
    elif nightly:
        problems.append("no trusted report: the trusted lane must report each harness (R11e)")
    else:
        problems.append("no trusted or nightly report: the trusted lane must report each harness (R11e)")

    if lane_source is not None:
        source = cases[("github", lane_source)]
        for h, n in _harness_counts(source, registered).items():
            if n == 0:
                problems.append(f"trusted lane ({lane_source} report): harness {h} has 0 executed cases")

    sides = {"github": _union(cases[k] for k in github_keys if k in cases)}
    if ("tier3", "fargate") in cases:
        sides["tier3"] = cases[("tier3", "fargate")]
    else:
        problems.append("no tier3 fargate report")

    for side, side_cases in sides.items():
        for h, n in _harness_counts(side_cases, registered).items():
            if n == 0:
                problems.append(f"{side} side: harness {h} has 0 executed cases")

    if "tier3" in sides:
        problems.extend(_compare(sides["github"], sides["tier3"], registered))
    return ParityResult(problems=problems, lane_source=lane_source)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--report", action="append", required=True, help="per-case report JSON (repeat)")
    p.add_argument("--registry", default=str(registry_lib.REGISTRY_PATH))
    args = p.parse_args(argv)
    try:
        registry = registry_lib.load(args.registry)
        # check() trusts the registry's shape; a malformed one is a usage error.
        invalid = registry_lib.validate(registry)
        if invalid:
            raise ValueError(f"invalid registry {args.registry}: {invalid[0]}")
        reports = []
        for path in args.report:
            with open(path, encoding="utf-8") as fh:
                reports.append(json.load(fh))
    except (OSError, ValueError) as exc:
        # tomllib.TOMLDecodeError and json.JSONDecodeError are ValueErrors.
        print(f"harness_parity: {exc}", file=sys.stderr)
        return 2
    result = check(registry, reports)
    for line in result.problems:
        print(f"FAIL {line}")
    if result.ok:
        print(f"harness parity OK (trusted lane from the {result.lane_source} report)")
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
