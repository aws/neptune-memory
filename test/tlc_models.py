#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run TLC on every committed model config and compare with the manifest.

T-MODEL-01 (features/unified-session-identity-tests.md): every cfg
under features/tlaplus/ and features/TOOLTRAP/ is model-checked, and each
result must equal the outcome recorded in test/fixtures/tlc-manifest.json:
``"pass"`` (no error) or the name of the invariant/property TLC reports as
violated (mutants and reachability witnesses). A cfg that is committed but
missing from the manifest fails, so a new model cannot skip the gate.

Each run happens in a scratch copy of the model's directory (TLC writes
TTrace files beside the spec) with a capped -metadir that is deleted
afterwards.

Usage:
    python3 test/tlc_models.py                       # all cfgs, check manifest
    python3 test/tlc_models.py --group usi           # one manifest group
    python3 test/tlc_models.py --group standalone    # slow cfgs, never in the default run
    python3 test/tlc_models.py --record              # print observed outcomes
Env: NM_TLA2TOOLS (jar path; default ~/tools/tla2tools.jar), NM_TLC_WORKERS.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MANIFEST = REPO / "test" / "fixtures" / "tlc-manifest.json"
ROOTS = ("features/tlaplus", "features/TOOLTRAP")
# Disk cap for one TLC run's states directory.
METADIR_CAP_BYTES = int(os.environ.get("NM_TLC_METADIR_CAP", str(8 << 30)))

_PASS = re.compile(r"Model checking completed\. No error has been found\.")
_VIOLATED = re.compile(
    r"Error: (?:Invariant|Action property) (\S+) is violated")
_TEMPORAL = re.compile(r"Error: Temporal propert(?:y (\S+) was|ies were) violated")
_DEADLOCK = re.compile(r"Error: Deadlock reached")


def committed_cfgs() -> list[str]:
    """Every .cfg under ROOTS, as repo-relative paths. Walks the tree rather
    than asking git: the CI image has no git (and no .git)."""
    found = set()
    for r in ROOTS:
        for p in (REPO / r).rglob("*.cfg"):
            if p.is_file():
                found.add(p.relative_to(REPO).as_posix())
    return sorted(found)


def module_for(cfg: str) -> Path:
    """The .tla a cfg checks: the longest-named module that prefixes the cfg's
    basename, in the cfg's directory or its parent (mutants/ subdirectories)."""
    p = REPO / cfg
    best = None
    for d in (p.parent, p.parent.parent):
        for tla in d.glob("*.tla"):
            if "_TTrace_" in tla.name:
                continue
            if p.stem == tla.stem or p.stem.startswith(tla.stem + "_"):
                if best is None or len(tla.stem) > len(best.stem):
                    best = tla
        if best:
            return best
    raise LookupError(f"no module for {cfg}")


def jar() -> str:
    j = os.environ.get("NM_TLA2TOOLS") or os.path.expanduser("~/tools/tla2tools.jar")
    if not os.path.isfile(j):
        raise FileNotFoundError(f"tla2tools.jar not found at {j} (set NM_TLA2TOOLS)")
    return j


def _dir_bytes(d: Path) -> int:
    total = 0
    for root, _, files in os.walk(d):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def run_cfg(cfg: str, workers: int, timeout: int) -> tuple[str, float, str]:
    """Return (outcome, seconds, log tail). outcome: pass | <name> | temporal |
    deadlock | error:<reason>."""
    tla = module_for(cfg)
    cfg_path = REPO / cfg
    with tempfile.TemporaryDirectory(prefix="nm-tlc-") as scratch:
        work = Path(scratch) / "model"
        shutil.copytree(tla.parent, work, ignore=shutil.ignore_patterns("*TTrace*", "states"))
        rel_cfg = cfg_path.relative_to(tla.parent)
        meta = Path(scratch) / "meta"
        meta.mkdir()
        cmd = ["java", "-XX:+UseParallelGC", "-cp", jar(), "tlc2.TLC",
               "-workers", str(workers), "-nowarning", "-metadir", str(meta),
               "-config", str(rel_cfg), tla.name]
        t0 = time.time()
        log_path = Path(scratch) / "tlc.log"
        log_f = open(log_path, "w")
        proc = subprocess.Popen(cmd, cwd=work, stdout=log_f,
                                stderr=subprocess.STDOUT, text=True)
        try:
            deadline = t0 + timeout
            while True:
                try:
                    proc.wait(timeout=5)
                    break
                except subprocess.TimeoutExpired:
                    if time.time() > deadline:
                        proc.kill()
                        proc.wait()
                        return "error:timeout", time.time() - t0, ""
                    if _dir_bytes(meta) > METADIR_CAP_BYTES:
                        proc.kill()
                        proc.wait()
                        return "error:disk-cap", time.time() - t0, ""
        finally:
            log_f.close()
        out_lines = log_path.read_text(errors="replace").splitlines()
        secs = time.time() - t0
    text = "\n".join(out_lines)
    tail = "\n".join(out_lines[-25:])
    if _PASS.search(text):
        return "pass", secs, tail
    m = _VIOLATED.search(text)
    if m:
        return m.group(1), secs, tail
    t = _TEMPORAL.search(text)
    if t:
        # Newer TLC names the property; 1.7.4 does not ("temporal").
        return (f"temporal:{t.group(1)}" if t.group(1) else "temporal"), secs, tail
    if _DEADLOCK.search(text):
        return "deadlock", secs, tail
    return "error:unparsed", secs, tail


def load_manifest() -> dict:
    return json.loads(MANIFEST.read_text())


_CFG_SECTIONS = {"SPECIFICATION", "INIT", "NEXT", "CONSTANT", "CONSTANTS",
                 "INVARIANT", "INVARIANTS", "CONSTRAINT", "CONSTRAINTS",
                 "ACTION_CONSTRAINT", "ACTION_CONSTRAINTS", "SYMMETRY", "VIEW",
                 "CHECK_DEADLOCK", "POSTCONDITION", "ALIAS"}


def cfg_properties(cfg: str) -> list[str]:
    """Names listed under PROPERTY/PROPERTIES in a cfg (comments stripped)."""
    names, inside = [], False
    for line in (REPO / cfg).read_text().splitlines():
        line = line.split("\\*", 1)[0].strip()
        if not line:
            continue
        head = line.split()[0]
        if head in ("PROPERTY", "PROPERTIES"):
            inside = True
            names += line.split()[1:]
        elif head in _CFG_SECTIONS:
            inside = False
        elif inside:
            names += line.split()
    return names


def matches(outcome: str, expect: str | None, cfg: str | None = None) -> bool:
    """Exact match, or TLC 1.7.4's UNNAMED temporal violation against an
    expected ``temporal:<Name>``. 1.7.4 does not say which property failed,
    so the unnamed outcome counts only when <Name> is the cfg's ONLY
    property; otherwise a different property's failure could pass the gate."""
    if outcome == expect:
        return True
    if not (outcome == "temporal" and expect and expect.startswith("temporal:")):
        return False
    return cfg is not None and cfg_properties(cfg) == [expect.split(":", 1)[1]]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", action="append", help="manifest group(s) to run")
    ap.add_argument("--record", action="store_true",
                    help="print observed outcomes as manifest JSON; do not compare")
    ap.add_argument("--only", action="append", help="cfg path substring filter")
    args = ap.parse_args(argv)
    workers = int(os.environ.get("NM_TLC_WORKERS", str(os.cpu_count() or 2)))
    cfgs = committed_cfgs()
    manifest = {} if args.record else load_manifest()["cfgs"]
    failures = []
    if not args.record and not args.group and not args.only:
        # Coverage both ways: every committed cfg has an expectation, and every
        # expectation names a committed cfg.
        missing = [c for c in cfgs if c not in manifest]
        stale = [c for c in manifest if c not in cfgs]
        for c in missing:
            failures.append(f"{c}: committed but not in {MANIFEST.name}")
        for c in stale:
            failures.append(f"{c}: in {MANIFEST.name} but not committed")
    # Group "standalone": too slow for the default run (over the 30 min
    # timeout); run only when named: --group standalone, or --only (see the
    # manifest _comment for how to run one with a bounded TLC).
    selected = [c for c in cfgs
                if (manifest.get(c, {}).get("group") in args.group if args.group
                    else bool(args.only)
                    or manifest.get(c, {}).get("group") != "standalone")
                and (not args.only or any(s in c for s in args.only))]
    if not selected:
        print("no cfgs selected")
        return 1
    observed = {}
    for c in selected:
        want = manifest.get(c, {})
        timeout = int(want.get("timeout", os.environ.get("NM_TLC_TIMEOUT", "1800")))
        outcome, secs, tail = run_cfg(c, workers, timeout)
        observed[c] = {"expect": outcome, "seconds": round(secs)}
        exp = want.get("expect")
        ok = args.record or matches(outcome, exp, c)
        print(f"{'OK ' if ok else 'BAD'} {c}: {outcome} ({secs:.0f}s)"
              + ("" if ok else f" expected {exp}"), flush=True)
        if not ok:
            failures.append(f"{c}: observed {outcome}, expected {exp}\n{tail}")
    if args.record:
        print(json.dumps(observed, indent=2))
        return 0
    for f in failures:
        print("FAIL", f)
    print(f"T-MODEL-01: {len(selected) - len([f for f in failures if 'observed' in f])}"
          f"/{len(selected)} cfgs as expected; {len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
