# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the harness parity comparator tests/harness_parity.py (R11, R20, R27; design 7.6).

Parity is per tree. Side 1 is the GitHub tree (H, trusted and nightly
reports); side 2 is the tier-3 Fargate run. The check fails when any of the
four harnesses (kirocrew, tmux, kiro-cli, claude-code) has no executed case on
either side, when the trusted lane itself has no case for one of them, or
when a file's executed case-id sets differ between the sides beyond what the
registry records. With a smoke trusted run, the nightly report stands in for
the trusted lane; a smoke subset is never compared with a full tier-3 run.

Harness tags and dispositions come from the registry, never from a report.
The fixtures in test/ci/fixtures/parity/ hold one report per lane and a small
registry with one file per harness, a parked file, an internal-only (I) file
and an H/I file whose internal cases run only on tier 3.
"""
import copy
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests import harness_parity, registry_lib  # noqa: E402

FIXTURES = os.path.join(ROOT, "test", "ci", "fixtures", "parity")


def _fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture
def registry():
    return registry_lib.load(os.path.join(FIXTURES, "registry.toml"))


@pytest.fixture
def reports():
    return {
        "H": _fixture("github_h.json"),
        "trusted": _fixture("github_trusted.json"),
        "smoke": _fixture("github_trusted_smoke.json"),
        "nightly": _fixture("github_nightly.json"),
        "tier3": _fixture("tier3_fargate.json"),
    }


def _drop_file(report, path):
    out = copy.deepcopy(report)
    out["files"] = [f for f in out["files"] if f["path"] != path]
    return out


def _check(registry, *reps):
    return harness_parity.check(registry, list(reps))


def test_fixture_registry_is_valid(registry):
    assert registry_lib.validate(registry) == []


def test_full_mode_fixtures_pass(registry, reports):
    result = _check(registry, reports["H"], reports["trusted"], reports["tier3"])
    assert result.ok, result.problems


def test_harness_with_zero_cases_fails(registry, reports):
    # Tier 3 loses its only claude-code file: that side now has 0 claude-code cases.
    tier3 = _drop_file(reports["tier3"], "test/test_claude.py")
    result = _check(registry, reports["H"], reports["trusted"], tier3)
    assert not result.ok
    assert any("claude-code" in p and "tier3" in p for p in result.problems), result.problems

    # Same on the GitHub side: no report carries a kiro-cli case.
    trusted = _drop_file(reports["trusted"], "test/test_kcli.py")
    result = _check(registry, reports["H"], trusted, reports["tier3"])
    assert any("kiro-cli" in p and "github" in p for p in result.problems), result.problems


def test_case_set_mismatch_fails_unless_dispositioned(registry, reports):
    # A case that runs on tier 3 but on no GitHub lane is a parity gap.
    tier3 = copy.deepcopy(reports["tier3"])
    for f in tier3["files"]:
        if f["path"] == "test/test_plain.py":
            f["case_ids"].append("test/test_plain.py::test_p3")
    result = _check(registry, reports["H"], reports["trusted"], tier3)
    assert not result.ok
    assert any("test/test_plain.py::test_p3" in p for p in result.problems), result.problems

    # A case only GitHub runs is a gap too.
    h = copy.deepcopy(reports["H"])
    for f in h["files"]:
        if f["path"] == "test/test_plain.py":
            f["case_ids"].append("test/test_plain.py::test_p9")
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("test/test_plain.py::test_p9" in p for p in result.problems), result.problems

    # The fixtures already hold differences the registry records: the parked
    # file and the I file run only on tier 3, and the H/I file's internal case
    # runs only there. None of those fail.
    clean = _check(registry, reports["H"], reports["trusted"], reports["tier3"])
    assert clean.ok, clean.problems

    # Remove the parked disposition and the same difference fails.
    reg = copy.deepcopy(registry)
    for e in reg["file"]:
        if e["path"] == "test/test_parked.py":
            del e["disposition"]
    result = _check(reg, reports["H"], reports["trusted"], reports["tier3"])
    assert any("test/test_parked.py" in p for p in result.problems), result.problems


def test_h_i_file_github_cases_must_run_on_tier3(registry, reports):
    # Lane H/I lets tier 3 run extra internal cases, not miss the public ones.
    tier3 = copy.deepcopy(reports["tier3"])
    for f in tier3["files"]:
        if f["path"] == "integrations/kirocrew/test/test_split.py":
            f["case_ids"] = ["integrations/kirocrew/test/test_split.py::test_s2_internal"]
    result = _check(registry, reports["H"], reports["trusted"], tier3)
    assert any("test_split.py::test_s1" in p for p in result.problems), result.problems


def test_internal_file_in_github_report_fails(registry, reports):
    h = copy.deepcopy(reports["H"])
    h["files"].append({
        "path": "test/test_internal.py",
        "harness": "none",
        "case_ids": ["test/test_internal.py::test_i1"],
    })
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("test/test_internal.py" in p and "lane I" in p for p in result.problems), result.problems


def test_trusted_lane_each_harness_nonzero(registry, reports):
    # The union still has kirocrew cases (H runs them), but the trusted lane
    # itself must run each of the four harnesses (R11e).
    trusted = _drop_file(reports["trusted"], "test/test_kc.py")
    result = _check(registry, reports["H"], trusted, reports["tier3"])
    assert not result.ok
    assert any("trusted" in p and "kirocrew" in p for p in result.problems), result.problems

    # A GitHub side with no trusted (or nightly) report cannot pass at all.
    result = _check(registry, reports["H"], reports["tier3"])
    assert any("trusted" in p for p in result.problems), result.problems


def test_smoke_mode_uses_nightly_report(registry, reports):
    # Smoke trusted + nightly: parity and the trusted-lane check use the
    # nightly, so the smoke subset (one kiro-cli case) does not fail them.
    result = _check(registry, reports["H"], reports["smoke"], reports["nightly"], reports["tier3"])
    assert result.ok, result.problems
    assert result.trusted_source == "nightly"

    # Smoke without a nightly report fails rather than comparing the subset.
    result = _check(registry, reports["H"], reports["smoke"], reports["tier3"])
    assert not result.ok
    assert any("nightly" in p for p in result.problems), result.problems

    # The smoke subset never feeds the GitHub side: a case only the smoke
    # report names is not counted, so it cannot hide a nightly gap.
    nightly = _drop_file(reports["nightly"], "test/test_claude.py")
    smoke = copy.deepcopy(reports["smoke"])
    smoke["files"].append({
        "path": "test/test_claude.py",
        "harness": "claude-code",
        "case_ids": ["test/test_claude.py::test_cc1"],
    })
    trusted_less_h = _drop_file(reports["H"], "test/test_claude.py")
    result = _check(registry, trusted_less_h, smoke, nightly, reports["tier3"])
    assert any("claude-code" in p for p in result.problems), result.problems


def test_full_mode_trusted_source_is_trusted(registry, reports):
    result = _check(registry, reports["H"], reports["trusted"], reports["nightly"], reports["tier3"])
    assert result.ok, result.problems
    assert result.trusted_source == "trusted"


def test_unknown_harness_tag_fails(registry, reports):
    h = copy.deepcopy(reports["H"])
    h["files"][0]["harness"] = "gemini-cli"
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("gemini-cli" in p for p in result.problems), result.problems


def test_report_harness_must_match_registry(registry, reports):
    # The registry is the source of the tag; a report that disagrees fails.
    h = copy.deepcopy(reports["H"])
    for f in h["files"]:
        if f["path"] == "test/test_plain.py":
            f["harness"] = "claude-code"
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("test/test_plain.py" in p and "registry" in p for p in result.problems), result.problems


def test_report_naming_unregistered_file_fails(registry, reports):
    tier3 = copy.deepcopy(reports["tier3"])
    tier3["files"].append({
        "path": "test/test_ghost.py",
        "harness": "none",
        "case_ids": ["test/test_ghost.py::test_g1"],
    })
    result = _check(registry, reports["H"], reports["trusted"], tier3)
    assert any("test/test_ghost.py" in p and "not registered" in p for p in result.problems), result.problems


@pytest.mark.parametrize("field,value", [
    ("schema", "nm-harness-parity-report/0"),
    ("side", "gitlab"),
    ("lane", "fargate"),
    ("mode", "partial"),
])
def test_malformed_report_header_fails(registry, reports, field, value):
    h = copy.deepcopy(reports["H"])
    h[field] = value
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert not result.ok


def test_case_id_must_belong_to_its_file(registry, reports):
    h = copy.deepcopy(reports["H"])
    h["files"][0]["case_ids"].append("test/test_other.py::test_x")
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("test/test_other.py::test_x" in p for p in result.problems), result.problems


def test_duplicate_lane_report_fails(registry, reports):
    result = _check(registry, reports["H"], reports["H"], reports["trusted"], reports["tier3"])
    assert any("more than one" in p for p in result.problems), result.problems


def test_commit_mismatch_fails(registry, reports):
    tier3 = copy.deepcopy(reports["tier3"])
    tier3["commit"] = "f" * 40
    result = _check(registry, reports["H"], reports["trusted"], tier3)
    assert any("commit" in p for p in result.problems), result.problems


def test_reports_on_another_public_commit_fail(registry, reports):
    # Every report names the public commit whose tree it tested (tier 3: its
    # Upstream-Commit), so a nightly from another day's main cannot be mixed
    # in, even in full mode where the nightly is optional.
    nightly = copy.deepcopy(reports["nightly"])
    nightly["commit"] = "a" * 40
    result = _check(registry, reports["H"], reports["trusted"], nightly, reports["tier3"])
    assert any("different public commits" in p and "github/nightly" in p for p in result.problems), \
        result.problems


def test_duplicate_case_id_fails(registry, reports):
    # The duplicate also runs on tier 3, so only the duplicate check sees it.
    h = copy.deepcopy(reports["H"])
    for f in h["files"]:
        if f["path"] == "test/test_plain.py":
            f["case_ids"].append("test/test_plain.py::test_p1")
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert "report fixture-github-H-full: case test/test_plain.py::test_p1 listed more than once" \
        in result.problems, result.problems


def test_duplicate_file_entry_fails(registry, reports):
    # The second entry names a case tier 3 also runs, so the case sets still
    # match; only the duplicate path check sees it.
    h = copy.deepcopy(reports["H"])
    h["files"].append({
        "path": "test/test_plain.py",
        "harness": "none",
        "case_ids": ["test/test_plain.py::test_p1"],
    })
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert "report fixture-github-H-full: test/test_plain.py listed more than once" in result.problems, \
        result.problems


@pytest.mark.parametrize("case", [
    "test/test_plain.py::test_p1",   # another file's case
    "test/test_kc.py::",             # empty case name
    "test/test_kc.pyx::test_k1",     # path prefix without the separator
])
def test_case_id_outside_its_file_fails_on_both_sides(registry, reports, case):
    # The same bad id on both sides, so the case-set comparison sees no gap;
    # the per-file prefix check must still fail it.
    h, tier3 = copy.deepcopy(reports["H"]), copy.deepcopy(reports["tier3"])
    for rep in (h, tier3):
        for f in rep["files"]:
            if f["path"] == "test/test_kc.py":
                f["case_ids"].append(case)
    result = _check(registry, h, reports["trusted"], tier3)
    assert any(f"case {case} does not belong to test/test_kc.py" in p for p in result.problems), \
        result.problems


def test_smoke_subset_never_joins_the_github_union(registry, reports):
    # A case only the smoke report names does not count on the GitHub side:
    # smoke's extra case is not a github-only gap ...
    smoke = copy.deepcopy(reports["smoke"])
    smoke["files"][0]["case_ids"].append("test/test_kcli.py::test_c9")
    result = _check(registry, reports["H"], smoke, reports["nightly"], reports["tier3"])
    assert result.ok, result.problems

    # ... and it cannot hide a nightly gap.
    nightly = copy.deepcopy(reports["nightly"])
    for f in nightly["files"]:
        if f["path"] == "test/test_kcli.py":
            f["case_ids"] = ["test/test_kcli.py::test_c1"]
    smoke = copy.deepcopy(reports["smoke"])
    smoke["files"][0]["case_ids"] = ["test/test_kcli.py::test_c1", "test/test_kcli.py::test_c2"]
    result = _check(registry, reports["H"], smoke, nightly, reports["tier3"])
    assert "test/test_kcli.py: test/test_kcli.py::test_c2 runs on tier3 but not on github" \
        in result.problems, result.problems


@pytest.mark.parametrize("lane", ["H", "nightly", "tier3"])
def test_smoke_mode_only_on_trusted_lane(registry, reports, lane):
    reps = {k: copy.deepcopy(v) for k, v in reports.items()}
    reps[lane]["mode"] = "smoke"
    result = _check(registry, reps["H"], reps["trusted"], reps["nightly"], reps["tier3"])
    assert any("only the trusted lane runs in smoke mode" in p for p in result.problems), result.problems


@pytest.mark.parametrize("value", [
    None,                                 # missing
    "",
    "main",                               # a ref, not a SHA
    "0123456789ABCDEF0123456789ABCDEF01234567",  # upper case
    "0123456789abcdef0123456789abcdef0123456",   # 39 hex
    "0123456789abcdef0123456789abcdef012345678",  # 41 hex
    40,
])
def test_commit_must_be_40_lowercase_hex(registry, reports, value):
    h = copy.deepcopy(reports["H"])
    if value is None:
        del h["commit"]
    else:
        h["commit"] = value
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("report fixture-github-H-full: commit" in p for p in result.problems), result.problems


@pytest.mark.parametrize("value", [None, "", ["fixture-run"], 7])
def test_run_must_be_a_nonempty_string(registry, reports, value):
    h = copy.deepcopy(reports["H"])
    if value is None:
        del h["run"]
    else:
        h["run"] = value
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("run id" in p for p in result.problems), result.problems


def test_unknown_report_key_fails(registry, reports):
    # A producer field this comparator does not know cannot change a verdict.
    h = copy.deepcopy(reports["H"])
    h["allow_diff"] = True
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("unknown key" in p and "allow_diff" in p for p in result.problems), result.problems


def test_unknown_file_key_fails(registry, reports):
    h = copy.deepcopy(reports["H"])
    h["files"][0]["skipped_ok"] = ["test/test_kc.py::test_k1"]
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("unknown key" in p and "skipped_ok" in p for p in result.problems), result.problems


def test_missing_tier3_report_fails(registry, reports):
    result = _check(registry, reports["H"], reports["trusted"], reports["nightly"])
    assert "no tier3 fargate report" in result.problems, result.problems


def test_missing_trusted_report_fails_even_with_nightly(registry, reports):
    # The nightly stands in for the trusted lane only for a smoke trusted run.
    result = _check(registry, reports["H"], reports["nightly"], reports["tier3"])
    assert any("no trusted report" in p for p in result.problems), result.problems


def test_case_ids_must_be_strings(registry, reports):
    h = copy.deepcopy(reports["H"])
    h["files"][0]["case_ids"].append(1)
    result = _check(registry, h, reports["trusted"], reports["tier3"])
    assert any("case_ids is not a list of strings" in p for p in result.problems), result.problems


def test_cli_invalid_registry_is_usage_error(tmp_path):
    # A malformed registry is a usage error (exit 2), not a parity failure.
    script = os.path.join(ROOT, "tests", "harness_parity.py")
    with open(os.path.join(FIXTURES, "registry.toml"), encoding="utf-8") as fh:
        text = fh.read()
    bad = tmp_path / "registry.toml"
    bad.write_text(text.replace('path = "test/test_plain.py"', "path = 1", 1), encoding="utf-8")
    args = [sys.executable, script, "--registry", str(bad)]
    for n in ("github_h.json", "github_trusted.json", "tier3_fargate.json"):
        args += ["--report", os.path.join(FIXTURES, n)]
    proc = subprocess.run(args, capture_output=True, text=True)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "registry" in proc.stderr, proc.stderr


def test_cli_exit_codes(tmp_path):
    script = os.path.join(ROOT, "tests", "harness_parity.py")
    reg = os.path.join(FIXTURES, "registry.toml")

    def run(*names):
        args = [sys.executable, script, "--registry", reg]
        for n in names:
            args += ["--report", os.path.join(FIXTURES, n)]
        return subprocess.run(args, capture_output=True, text=True)

    ok = run("github_h.json", "github_trusted.json", "tier3_fargate.json")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    bad = run("github_h.json", "github_trusted_smoke.json", "tier3_fargate.json")
    assert bad.returncode == 1, bad.stdout + bad.stderr
    missing = run("does_not_exist.json")
    assert missing.returncode == 2, missing.stdout + missing.stderr


def test_public_module_does_not_import_edition():
    with open(os.path.join(ROOT, "tests", "harness_parity.py"), encoding="utf-8") as fh:
        text = fh.read()
    # Public files must not import edition/ (edition/test/test_overlay_check.py).
    assert "import edition" not in text and "from edition" not in text


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
