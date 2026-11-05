#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T-MODEL-01: the formal models pass TLC and their mutants fail.

features/unified-session-identity-tests.md T-MODEL-01. Driven by
test/tlc_models.py and the expectations in test/fixtures/tlc-manifest.json:

  1. coverage (every build): every committed cfg under features/tlaplus/ and
     features/TOOLTRAP/ has a manifest entry, and every entry names a
     committed cfg, so a new model cannot skip the gate. Needs no TLC.
  2. TLC (on demand, not per build): TLC runs when a model changes, to decide
     whether the models are valid. ``python3 test/tlc_models.py`` runs every
     cfg; ``NM_TLC_RUN=1 pytest test/test_model_01.py`` runs the fast "ci"
     group. Without NM_TLC_RUN the TLC test skips.
"""
from __future__ import annotations

import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tlc_models as tm  # noqa: E402


@pytest.fixture(scope="module")
def _tlc():
    if os.environ.get("NM_TLC_RUN") != "1":
        pytest.skip("TLC runs on demand (NM_TLC_RUN=1), not per build")
    try:
        tm.jar()
    except FileNotFoundError as e:
        pytest.skip(str(e))
    if not shutil.which("java"):
        pytest.skip("java not installed")


def test_manifest_covers_every_committed_cfg():
    """Needs neither TLC nor java: runs everywhere, so no committed model can
    skip the gate."""
    cfgs = set(tm.committed_cfgs())
    manifest = tm.load_manifest()["cfgs"]
    assert cfgs, "no committed cfgs found"
    missing = sorted(cfgs - set(manifest))
    stale = sorted(set(manifest) - cfgs)
    assert not missing, f"cfgs without an expected outcome: {missing}"
    assert not stale, f"manifest entries with no committed cfg: {stale}"
    for c, e in manifest.items():
        assert e.get("group") in ("ci", "full", "standalone"), f"{c}: group {e.get('group')!r}"
        assert e.get("expect"), f"{c}: no expected outcome"
        assert not str(e["expect"]).startswith("error"), f"{c}: expects {e['expect']}"
        exp = str(e["expect"])
        if exp.startswith("temporal:"):
            # TLC 1.7.4 does not name the violated temporal property, so the
            # expectation is only checkable when it is the cfg's sole property.
            assert tm.cfg_properties(c) == [exp.split(":", 1)[1]], \
                f"{c}: expects {exp} but lists properties {tm.cfg_properties(c)}"


def test_unnamed_temporal_matches_only_a_sole_property(tmp_path, monkeypatch):
    """TLC 1.7.4 does not name the violated temporal property: 'temporal'
    satisfies 'temporal:X' only when X is the cfg's only property."""
    monkeypatch.setattr(tm, "REPO", tmp_path)
    (tmp_path / "one.cfg").write_text("SPECIFICATION Spec\nPROPERTY\n    X\nCHECK_DEADLOCK FALSE\n")
    (tmp_path / "two.cfg").write_text("PROPERTIES X Y  \\* comment\nINVARIANT TypeOK\n")
    assert tm.cfg_properties("one.cfg") == ["X"]
    assert tm.cfg_properties("two.cfg") == ["X", "Y"]
    assert tm.matches("temporal", "temporal:X", "one.cfg")
    assert not tm.matches("temporal", "temporal:X", "two.cfg")
    assert not tm.matches("temporal", "temporal:Y", "one.cfg")
    assert not tm.matches("temporal", "temporal:X")          # no cfg: not checkable
    assert tm.matches("Inv", "Inv") and not tm.matches("pass", "Inv", "one.cfg")


def test_ci_group_matches_manifest(_tlc):
    workers = int(os.environ.get("NM_TLC_WORKERS", str(os.cpu_count() or 2)))
    manifest = tm.load_manifest()["cfgs"]
    ci = [c for c in tm.committed_cfgs() if manifest.get(c, {}).get("group") == "ci"]
    assert ci, "empty ci group"
    bad = []
    for c in ci:
        want = manifest[c]
        outcome, secs, tail = tm.run_cfg(c, workers, int(want.get("timeout", 600)))
        ok = tm.matches(outcome, want["expect"], c)
        print(f"{'OK ' if ok else 'BAD'} {c}: {outcome} ({secs:.0f}s)",
              flush=True)
        if not ok:
            bad.append(f"{c}: observed {outcome}, expected {want['expect']}\n{tail}")
    # A mutant/witness that stops failing, or a model that starts failing,
    # are both regressions.
    assert not bad, "\n\n".join(bad)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-xvs", "-p", "no:cacheprovider"]))
