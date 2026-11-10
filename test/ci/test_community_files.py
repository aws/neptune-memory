# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Community file checks: SECURITY.md, CODE_OF_CONDUCT.md, the PR template
and the issue templates.

* The PR template asks for a CHANGELOG line and carries the inbound
  contribution (OSPO) statement, or its owner placeholder
  ``<<OWNER-TEXT-REQUIRED:ospo-inbound-statement>>`` until the owner supplies
  the text.
* SECURITY.md and CODE_OF_CONDUCT.md hold the organisation-default texts, or
  their owner placeholders until the owner supplies them; once filled, the
  exact owner-supplied text (the standard AWS open-source texts). No contact
  address or policy is invented here.
* ``tests/check_owner_text.py`` exits 1 on any owner placeholder, so the
  export refuses until every owner text is filled. It is exercised on the
  fixtures in ``test/ci/fixtures/owner_text/`` (one with a placeholder, one
  filled), so this test is green while the real files still hold
  placeholders.
* Blank issues are off and the issue chooser sends security reports to
  SECURITY.md instead of a public issue.
* The public community files carry no internal design or ticket ids.
"""

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import repo_identity as ident  # noqa: E402
from tests import registry_lib  # noqa: E402

CHECKER = ROOT / "tests" / "check_owner_text.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "owner_text"
GITHUB = ROOT / ".github"
PR_TEMPLATE = GITHUB / "pull_request_template.md"
ISSUE_DIR = GITHUB / "ISSUE_TEMPLATE"
SECURITY = ROOT / "SECURITY.md"
COC = ROOT / "CODE_OF_CONDUCT.md"

COMMUNITY_FILES = (
    "SECURITY.md",
    "CODE_OF_CONDUCT.md",
    ".github/pull_request_template.md",
    ".github/ISSUE_TEMPLATE/bug.yml",
    ".github/ISSUE_TEMPLATE/feature.yml",
    ".github/ISSUE_TEMPLATE/config.yml",
)

# Owner texts this change introduces. Each stays a placeholder until the
# owner supplies the verbatim text.
OSPO = "<<OWNER-TEXT-REQUIRED:ospo-inbound-statement>>"
SECURITY_TEXT = "<<OWNER-TEXT-REQUIRED:security-policy>>"
COC_TEXT = "<<OWNER-TEXT-REQUIRED:code-of-conduct>>"

# The owner-supplied texts (owner decision 2026-11-03: the standard AWS
# open-source texts). Once a file is filled it must hold exactly this text,
# compared with whitespace collapsed, so nothing is paraphrased or invented.
OSPO_FILLED = ("By submitting this pull request, I confirm that you can use, modify, "
               "copy, and redistribute this contribution, under the terms of your choice.")
SECURITY_FILLED = ("If you discover a potential security issue in this project we ask that "
                   "you notify AWS/Amazon Security via our [vulnerability reporting page]"
                   "(http://aws.amazon.com/security/vulnerability-reporting/). Please do "
                   "**not** create a public github issue.")
COC_FILLED = ("This project has adopted the [Amazon Open Source Code of Conduct]"
              "(https://aws.github.io/code-of-conduct). For more information see the "
              "[Code of Conduct FAQ](https://aws.github.io/code-of-conduct-faq) or contact "
              "opensource-codeofconduct@amazon.com with any additional questions or comments.")


def _collapse(text):
    return " ".join(text.split())

# The same rule as test_governance_files.py: open-decision, task, graph,
# requirement ids and design section references stay out of public files.
DESIGN_ID_RE = re.compile(
    r"\bOD-[0-9]+\b"
    r"|\bT[0-9]{2,3}[a-z]?\b"
    r"|\b[DIP]-[0-9a-f]{8}\b"
    r"|\bR[0-9]{1,3}\b"
    r"|\bdesign\s*§"
)


def _run_checker(*args):
    return subprocess.run(
        [sys.executable, str(CHECKER), *map(str, args)],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )


def _section(markdown, heading):
    """Body of the ``## heading`` section, up to the next ``## ``."""
    m = re.search(rf"(?ms)^##\s+{re.escape(heading)}\s*$\n(.*?)(?=^##\s|\Z)", markdown)
    return None if m is None else m.group(1)


def _strip_comments(text):
    return re.sub(r"(?s)<!--.*?-->", "", text).strip()


# --- tests ------------------------------------------------------------------


def test_pr_template_has_changelog_field_and_ospo_placeholder_or_statement():
    text = PR_TEMPLATE.read_text(encoding="utf-8")

    changelog = _section(text, "CHANGELOG")
    assert changelog is not None, "PR template has no '## CHANGELOG' section"
    assert re.search(r"(?m)^CHANGELOG:", changelog), (
        "the CHANGELOG section has no 'CHANGELOG:' field line"
    )
    assert "[Unreleased]" in changelog, "the CHANGELOG prompt must name [Unreleased]"

    licensing = _section(text, "Licensing")
    assert licensing is not None, "PR template has no '## Licensing' section"
    body = _strip_comments(licensing)
    placeholders = re.findall(r"<<[^>]*>>", body)
    if placeholders:
        # Unfilled: exactly the OSPO placeholder, nothing invented beside it.
        assert body == OSPO, f"Licensing must be only {OSPO!r} until filled: {body!r}"
    else:
        # Filled: a real statement, not an empty section, and the owner's text.
        assert len(body.split()) >= 5, f"Licensing statement is empty: {body!r}"
        assert _collapse(body) == OSPO_FILLED, f"Licensing is not the owner text: {body!r}"
    # The placeholder never appears outside the Licensing section.
    assert text.count("OWNER-TEXT-REQUIRED") == len(placeholders)


def test_check_owner_text_flags_placeholder_fixture_and_passes_filled_fixture(tmp_path):
    flagged = _run_checker(FIXTURES / "placeholder")
    assert flagged.returncode == 1, flagged.stdout + flagged.stderr
    assert "security-policy" in flagged.stdout
    assert "ospo-inbound-statement" in flagged.stdout
    # The spaced form is caught too.
    assert "code-of-conduct" in flagged.stdout

    filled = _run_checker(FIXTURES / "filled")
    assert filled.returncode == 0, filled.stdout + filled.stderr

    # A missing target is an error, never a vacuous pass.
    missing = _run_checker(tmp_path / "absent.md")
    assert missing.returncode == 2, missing.stdout + missing.stderr

    # An empty directory has nothing to check: an error, not a pass.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _run_checker(empty).returncode == 2

    # The default targets are the real owner-text files. The checker refuses
    # while any of them holds a placeholder and passes once all are filled;
    # test_real_tree_has_no_owner_text_placeholder pins the filled state.
    real = _run_checker()
    from tests import check_owner_text

    assert check_owner_text.DEFAULT_TARGETS, "the checker has no default targets"
    unfilled = any("OWNER-TEXT-REQUIRED" in (ROOT / f).read_text(encoding="utf-8")
                   for f in check_owner_text.DEFAULT_TARGETS)
    assert real.returncode == (1 if unfilled else 0), real.stdout + real.stderr


def test_real_tree_has_no_owner_text_placeholder():
    # The owner texts are filled (owner decision 2026-11-03), so the real
    # tree must stay that way: no default target holds a placeholder and the
    # checker that gates the export exits 0. Unlike the conditional checks
    # above, a placeholder put back into any target fails here.
    from tests import check_owner_text

    for rel in check_owner_text.DEFAULT_TARGETS:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert not check_owner_text.TOKEN_RE.search(text), f"{rel} holds an owner placeholder"
    real = _run_checker()
    assert real.returncode == 0, real.stdout + real.stderr


def test_texts_equal_supplied_owner_texts_verbatim():
    # Each filled file holds exactly the owner-supplied text (the standard
    # AWS open-source texts), whitespace collapsed, with no placeholder
    # fallback: the PR template's Licensing section, and the bodies of
    # SECURITY.md and CODE_OF_CONDUCT.md below their headings.
    licensing = _section(PR_TEMPLATE.read_text(encoding="utf-8"), "Licensing")
    assert licensing is not None, "PR template has no '## Licensing' section"
    assert _collapse(_strip_comments(licensing)) == OSPO_FILLED
    for path, filled in ((SECURITY, SECURITY_FILLED), (COC, COC_FILLED)):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        rest = re.sub(r"(?m)^#.*$", "", body)
        assert _collapse(rest) == filled, f"{path.name} is not the owner text: {rest!r}"


def test_check_owner_text_fails_closed_on_non_utf8_file(tmp_path):
    # A placeholder beside one Latin-1 byte must not be skipped as "binary":
    # an undecodable file is an error (exit 2), never a pass (review T48 M1).
    path = tmp_path / "SECURITY.md"
    path.write_bytes(b"# S\n\xe9\n<<OWNER-TEXT-REQUIRED:security-policy>>\n")
    result = _run_checker(path)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "UTF-8" in result.stderr

    # The same holds for a file found by walking a directory.
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "ok.md").write_text("filled\n", encoding="utf-8")
    (tree / "bad.md").write_bytes(b"\xff\xfe junk\n")
    assert _run_checker(tree).returncode == 2


@pytest.mark.parametrize("body", [
    "<<owner-text-required:security-policy>>",          # lowercase
    "<<Owner-Text-Required:x>>",                         # mixed case
    "<<OWNER-TEXT-REQUIRED:ospo.statement>>",            # dotted name
    "<<OWNER-TEXT\u200b-REQUIRED:security-policy>>",     # ZWSP in the marker
    "<<OWNER-\u200bTEXT-REQUIRED:x\u2060>>",             # word joiner too
    "<<OWNER-TEXT-REQUIRED:\nsecurity-policy>>",         # wrapped after colon
    "<<OWNER-TEXT-\nREQUIRED:security-policy>>",         # wrapped in the marker
    "<<OWNER-TEXT-REQUIRED:security-\npolicy>>",         # wrapped in the name
    "OWNER-TEXT-REQUIRED security-policy",               # malformed marker
])
def test_check_owner_text_flags_placeholder_variants(tmp_path, body):
    # Any case-insensitive OWNER-TEXT-REQUIRED left in a file, after invisible
    # characters are dropped and across line breaks, is a placeholder
    # (review T48 L1).
    path = tmp_path / "SECURITY.md"
    path.write_text(f"# Security\n\n{body}\n", encoding="utf-8")
    result = _run_checker(path)
    assert result.returncode == 1, result.stdout + result.stderr
    # Reported on the line where the placeholder starts.
    assert f"{path}:3:" in result.stdout


def test_security_issue_template_redirects_to_security_md():
    config = yaml.safe_load((ISSUE_DIR / "config.yml").read_text(encoding="utf-8"))
    assert config.get("blank_issues_enabled") is False
    links = config.get("contact_links") or []
    security_url = f"{ident.GITHUB_URL}/blob/HEAD/SECURITY.md"
    redirects = [link for link in links if link.get("url") == security_url]
    assert len(redirects) == 1, f"no single contact link to {security_url}: {links}"
    assert re.search(r"(?i)security", redirects[0]["name"])
    assert re.search(r"(?i)public issue", redirects[0]["about"])
    assert SECURITY.is_file()

    # SECURITY.md and CODE_OF_CONDUCT.md hold the org text or its placeholder.
    for path, marker, filled in ((SECURITY, SECURITY_TEXT, SECURITY_FILLED),
                                 (COC, COC_TEXT, COC_FILLED)):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        rest = re.sub(r"(?m)^#.*$", "", body).strip()
        if "OWNER-TEXT-REQUIRED" in rest:
            assert rest == marker, f"{path.name}: only {marker!r} until filled: {rest!r}"
        else:
            assert len(rest.split()) >= 5, f"{path.name} is empty"
            assert _collapse(rest) == filled, f"{path.name} is not the owner text: {rest!r}"

    # The issue forms are valid and also point security reports away.
    for name in ("bug.yml", "feature.yml"):
        form = yaml.safe_load((ISSUE_DIR / name).read_text(encoding="utf-8"))
        assert form["name"] and form["description"], name
        body = form["body"]
        ids = [e["id"] for e in body if "id" in e]
        assert len(ids) == len(set(ids)), f"{name}: duplicate ids {ids}"
        assert any(e.get("validations", {}).get("required") for e in body), name
        notes = " ".join(e.get("attributes", {}).get("value", "")
                         for e in body if e["type"] == "markdown")
        assert security_url in notes, f"{name} does not point to SECURITY.md"


def test_community_files_carry_no_design_or_internal_ids():
    for bad in ("OD" + "-7", "T" + "48", "D" + "-20325777", "(R" + "9)"):
        assert DESIGN_ID_RE.search(bad), bad
    # The owner texts name public Amazon addresses (the AWS vulnerability
    # reporting page and the code-of-conduct mailbox). Exactly those pinned
    # texts are exempt from the internal-host scan; anything else still hits.
    owner_texts = {"SECURITY.md": SECURITY_FILLED, "CODE_OF_CONDUCT.md": COC_FILLED,
                   ".github/pull_request_template.md": OSPO_FILLED}
    assert registry_lib.find_internal_ids("mail x" + "@" + "amazon" + ".com")  # not exempt by shape
    hits = {}
    for rel in COMMUNITY_FILES:
        text = (ROOT / rel).read_text(encoding="utf-8")
        found = [line for line in text.splitlines() if DESIGN_ID_RE.search(line)]
        scanned = text
        if rel in owner_texts:
            scanned = _collapse(text).replace(owner_texts[rel], "")
        found += registry_lib.find_internal_ids(scanned)
        if found:
            hits[rel] = found
    assert not hits, hits


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
