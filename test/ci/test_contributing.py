# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""CONTRIBUTING.md states what contributors need to know.

CONTRIBUTING.md is public. These checks cover the statements the design
requires it to make: the fork model and lanes, that graph tests cannot run
outside the project's CI and how to ask for ``/trusted-preview``, how
trusted-lane results are reported, the re-review target after a red, the
revert and re-land rule, the no-gitlink rule, the generated reserved-paths
section markers and the maintainer section.

It also checks that the file carries nothing internal: no decision or task
ids, no internal hosts, no unscoped owner-text placeholder. This test is
public, so it must not import ``edition/``; the gate-category check lives in
``edition/test/test_contributing_categories.py``.
"""

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTRIBUTING = ROOT / "CONTRIBUTING.md"

BEGIN = "<!-- BEGIN GENERATED: reserved-paths -->"
END = "<!-- END GENERATED: reserved-paths -->"

# The owner supplied the maintainership text (owner list, 2026-11-03), so
# CONTRIBUTING holds no owner-text placeholder.
OWNER_TEXT_NAMES = set()
MAINTAINER_TEAM = "@aws/neptune-memory"
# The maintainers are named by team only (owner decision, 2026-11-04): no
# personal handle appears in this public file.
MAINTAINERS_TEXT = (f"The maintainers are the members of the {MAINTAINER_TEAM} team. "
                    "That team owns the paths listed in `.github/CODEOWNERS`.")


@pytest.fixture(scope="module")
def text():
    return CONTRIBUTING.read_text(encoding="utf-8")


def _flat(text):
    """``text`` lower-cased with runs of whitespace (line wraps) as one space."""
    return re.sub(r"\s+", " ", text).lower()


def _section(text, heading):
    """The body under the ``## heading`` (up to the next ``##``), flattened."""
    m = re.search(rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    assert m, f"CONTRIBUTING has no '## {heading}' section"
    return _flat(m.group(1))


def test_states_graph_tests_cannot_run_outside_ci_and_trusted_preview(text):
    body = _section(text, "Tests that need a graph")
    assert "cannot be run outside the project's ci" in body
    # How to ask for a preview, and who can start one.
    assert "`/trusted-preview`" in body
    assert "maintainer" in body
    # Preview is advisory; full trusted tests run only in the merge queue.
    assert "advisory" in body
    assert "only in the merge queue" in body
    # More detail on request, with its target.
    assert "2 business days" in body


def test_states_fork_model_and_lanes(text):
    body = _section(text, "How a change gets in")
    assert "fork" in body and "merge queue" in body
    lanes = _section(text, "Checks and what they mean")
    for check in ("public-lint", "lint", "reserved-paths", "generated-up-to-date",
                  "unit-h", "oss-gate", "trusted", "trusted-preview"):
        assert f"`{check}`" in lanes, check
    assert "no secrets" in lanes


def test_states_how_trusted_results_are_reported(text):
    body = _section(text, "How trusted-lane results are reported")
    assert "full logs" in body and "private" in body
    assert "excerpt withheld" in body
    assert "retried once" in body


def test_states_rereview_revert_and_response_targets(text):
    body = _flat(text)
    assert "re-reviews within 1 business day" in body
    assert "reverted" in body and "re-landed" in body and "authorship" in body
    # The public issue can only name tests a contributor can see.
    assert "the failing tests in this repository" in body
    assert "first response" in body and "5 days" in body
    assert "workflow runs" in body and "1 business day" in body
    assert "business hours" in body


def test_states_no_gitlinks(text):
    body = _section(text, "Repository rules")
    assert "submodule" in body and "gitlink" in body


def test_reserved_paths_section_markers(text):
    # One generated section, BEGIN before END, both on their own lines, under
    # the reserved-paths heading. The reserved-paths generator owns what is
    # between.
    assert text.count(BEGIN) == 1 and text.count(END) == 1
    lines = text.splitlines()
    assert BEGIN in lines and END in lines
    b, e = lines.index(BEGIN), lines.index(END)
    assert b < e
    heading = max(i for i, line in enumerate(lines[:b]) if line.startswith("## "))
    assert lines[heading] == "## Reserved paths"


def test_maintainer_section(text):
    body = _section(text, "For maintainers")
    assert "core changes" in body and "pull request" in body
    assert "linked" in body
    assert "break-glass" in body
    # The approver pool is not only maintainers.
    assert "needs two approvals" in body
    assert "two maintainer approvals" not in body


def test_maintainers_are_the_owner_list(text):
    body = _section(text, "Becoming a maintainer")
    assert _flat(MAINTAINERS_TEXT) in body  # _section lower-cases
    # The team is the only handle: no personal maintainer handle.
    assert re.findall(r"@[\w./-]*\w", body) == [MAINTAINER_TEAM.lower()]
    # How maintainership is granted (owner text, 2026-11-03).
    assert "nominated by the existing maintainers" in " ".join(body.split())
    # The team is the CODEOWNERS owner (test/ci/test_codeowners.py).
    owners = (ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    assert any(line.split()[-1] == MAINTAINER_TEAM for line in owners.splitlines()
               if line.strip() and not line.startswith("#"))


def test_owner_text_is_only_the_scoped_name(text):
    names = set(re.findall(r"<<\s*OWNER-TEXT-REQUIRED\s*:\s*([A-Za-z0-9_-]*)\s*>>", text))
    assert names == OWNER_TEXT_NAMES
    # Nothing that looks like a mangled marker either.
    assert not re.findall(r"(?i)owner-text-required", text)


def test_owner_text_checker_covers_contributing():
    # The export refuses a placeholder in CONTRIBUTING: it is a default
    # target of tests/check_owner_text.py, which reports the scoped name. The
    # file itself is now filled.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tests import check_owner_text

    assert "CONTRIBUTING.md" in check_owner_text.DEFAULT_TARGETS
    assert check_owner_text.placeholders(CONTRIBUTING.read_text(encoding="utf-8")) == []
    planted = CONTRIBUTING.read_text(encoding="utf-8") + "\n<<OWNER-TEXT-REQUIRED:maintainership>>\n"
    assert {name for _, name in check_owner_text.placeholders(planted)} == {"maintainership"}


# Internal references that must never appear in this public file.
_INTERNAL = (
    re.compile(r"\b(?:D|I|T|CN|E|P|A|S|EV|PR|R)-[0-9a-f]{8,12}\b"),  # graph ids
    re.compile(r"\bCR-\d+\b"),
    re.compile(r"(?i)\b(?:[\w-]+\.)*(?:amazon\.(?:com|dev)|a2z\.com|aws\.dev|"
               r"amazon\.work|corp\.amazon)\b"),
    re.compile(r"(?i)@amazon\."),
    re.compile(r"\b\d{12}\b"),  # account ids
    re.compile(r"\b(?:r\d+|rv)-[a-z]{2,4}\b"),  # design review tags
    re.compile(r"§\s*\d"),  # design section references
    re.compile(r"\bOD-\d+\b"),
)


def test_no_internal_references(text):
    hits = [(n, m.group(0)) for n, line in enumerate(text.splitlines(), 1)
            for rx in _INTERNAL for m in rx.finditer(line)]
    assert not hits, hits


# Built by concatenation with made-up ids so this exported file carries no
# literal internal host or real id (the test_registry_schema.py convention).
@pytest.mark.parametrize("line", [
    "see D-" + "0" * 8, "task T-" + "0" * 8, "CN-" + "0" * 8, "CR-" + "1" * 9,
    "https:" + "//w.amazon" + ".com/x", "code.amazon" + ".com", "x@" + "amazon" + ".com",
    "1234" + "56789012", "per " + "§" + "5.5", "OD" + "-3", "(r3" + "-oss)",
])
def test_internal_reference_scan_catches(line):
    assert any(rx.search(line) for rx in _INTERNAL), line


def test_this_public_file_has_no_literal_internal_references():
    # This file is exported (test/ci/**), so its own source must pass the
    # same scan: fixtures above are built by concatenation and use made-up
    # ids, as in test_registry_schema.py.
    src = Path(__file__).read_text(encoding="utf-8")
    # The license header names the copyright holder's legal entity; only that
    # exact form is dropped before the scan.
    src = src.replace("Amazon" + ".com, Inc.", "")
    hits = [(n, m.group(0)) for n, line in enumerate(src.splitlines(), 1)
            for rx in _INTERNAL for m in rx.finditer(line)]
    assert not hits, hits


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
