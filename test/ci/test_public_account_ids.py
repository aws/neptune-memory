# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""No AWS account id in a public file (wave-6 1c review L9).

A 12-digit account id names an internal deployment (the Fargate CI
account, an image registry, a developer account). Published, it tells an
outsider which account to probe and ties the public tree to one internal
setup. Every file the export would publish, under any open-decision answer,
must carry none.

The scan looks for a run of exactly 12 digits that is not part of a longer
word, and for the dashed console form ``1234-5678-9012``. It does not treat
these as account ids: the last group of a whole UUID
(``12345678-abcd-ef01-2345-678901234567``) and a word that is a graph id
``g-000000000000`` or a session id ``s-919900000007``. Documented example
ids used by tests are allowed by name below, each with the reason it is safe.

In a checkout that carries the export classifier (``ci/sync``) the public
files are those it classifies public under every combination of OD-7, OD-8
and OD-9 answers. In the published tree, which has no classifier, every
tracked file is public.
"""
import itertools
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Example ids a test or doc may carry. None names a real account.
ALLOWED = {
    "123456789012": "the AWS documentation example account id",
    "111122223333": "the AWS documentation example account id",
    "111111111111": "a placeholder pair in test_supervisor_mgmt.py",
    "222222222222": "a placeholder pair in test_supervisor_mgmt.py",
    "000000000000": "an all-zero placeholder",
    "987654321098": "an obvious placeholder in a sanitizer test",
}

_TWELVE = re.compile(r"(?<![0-9A-Za-z_])[0-9]{12}(?![0-9A-Za-z_])")
# The AWS console form, 1234-5678-9012, as three dashed groups on their own.
_DASHED = re.compile(r"(?<![0-9A-Za-z_-])([0-9]{4})-([0-9]{4})-([0-9]{4})(?![0-9A-Za-z_-])")
# What may sit right before 12 digits that are not an account id: the first
# four groups of a whole UUID (8-4-4-4 hex, not part of a longer word), or a
# graph or session id prefix (g-, s-) that starts a word, not one inside a
# longer dashed name such as ``bucket-s-`` (wave-6 1c re-review L-E: any 4 hex
# then "-" used to pass, so ``logs-2024-<id>`` and ``bucket-cafe-<id>`` did).
_NOT_ACCOUNT_BEFORE = re.compile(
    r"(?:(?<![0-9A-Za-z-])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
    r"|(?<![0-9A-Za-z_-])[gs]-)$")


def account_ids(text):
    """``[(line, id)]`` for every account-id-shaped run in *text* that is not
    allowed: 12 digits on their own, not a UUID tail or a prefixed id, and
    the dashed ``1234-5678-9012`` form (reported without its dashes)."""
    out = []
    for m in _TWELVE.finditer(text):
        if _NOT_ACCOUNT_BEFORE.search(text[max(0, m.start() - 30):m.start()]):
            continue
        if m.group() in ALLOWED:
            continue
        out.append((m.start(), m.group()))
    for m in _DASHED.finditer(text):
        acct = "".join(m.groups())
        if acct not in ALLOWED:
            out.append((m.start(), acct))
    return [(text.count("\n", 0, pos) + 1, acct) for pos, acct in sorted(out)]


def _tracked():
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True,
                             capture_output=True).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [p for p in out.split("\0") if p]


def public_files(paths):
    """The paths published under any open-decision answer; every path in a
    tree with no export classifier (the published tree)."""
    try:
        from ci.sync import od_params
        from ci.sync import paths as classifier
    except ImportError:
        return sorted(paths)
    keys = sorted(od_params.ALLOWED)
    out = set()
    for answers in itertools.product(*(od_params.ALLOWED[k] for k in keys)):
        internal, public = classifier.effective_globs(ROOT, dict(zip(keys, answers)))
        out |= set(classifier.classify(list(paths), internal, public).public)
    return sorted(out)


# --- the checker on synthetic text --------------------------------------------

# Synthetic ids, built at run time so this public file carries no 12-digit run.
_FAKE_A, _FAKE_B = "5" * 12, "7" * 12


@pytest.mark.parametrize("text", [
    f"# Fargate CI on ECS (account {_FAKE_A})",
    f"IMAGE={_FAKE_A}.dkr.ecr.us-east-1.amazonaws.com/x:1",
    f"arn:aws:iam::{_FAKE_B}:role/NeptuneMemory",
    f"s3://neptune-test-logs-{_FAKE_B}/run",
    f"--account={_FAKE_B}",
    _FAKE_A,
    # Wave-6 1c re-review L-E: 4 hex then "-" is not a UUID; a g-/s- inside a
    # longer name is not a graph or session id; the dashed console form.
    f"s3://nm-ci-logs-2024-{_FAKE_A}/x",
    f"bucket-cafe-{_FAKE_B}",
    f"name-s-{_FAKE_A}",
    f"stack-g-{_FAKE_B}",
    "-".join(["5555"] * 3),
    f"account {'-'.join(['7777'] * 3)} (console)",
])
def test_checker_finds_an_account_id(text):
    assert [i for _, i in account_ids(text)], text


@pytest.mark.parametrize("text", [
    'RESUME_ID="12345678-abcd-ef01-2345-678901234567"',
    "sess_0f8d2c1e-1111-4222-8333-944455556666",
    "NEPTUNE_GRAPH_ID=g-000000000000",
    "session/s-919900000007",
    "arn:aws:sts::123456789012:assumed-role/x",
    "--account=111122223333",
    "1234567890123 and 12345678901 are not 12 digits",
    "build 6322564585 is ten digits",
    "uuid 12345678-ABCD-EF01-2345-678901234567 in upper case",
    "--resume=s-919900000007",
    "'g-000000000000'",
    "-".join(["1234"] * 4) + " is a 16-digit card-like run",
    "-".join(["1111", "2222", "3333"]) + "-4444 is not three groups",
])
def test_checker_passes_non_account_numbers(text):
    assert account_ids(text) == [], text


def test_checker_reports_the_line():
    assert account_ids(f"a\nb\n(account {_FAKE_A})\n") == [(3, _FAKE_A)]


def test_a_dashed_id_is_reported_without_its_dashes():
    assert account_ids("x " + "-".join(["5555"] * 3)) == [(1, _FAKE_A)]
    # An allowed example id stays allowed in its dashed form.
    assert account_ids("1234-5678-9012") == []


# --- the tree ------------------------------------------------------------------


def test_public_files_cover_every_open_decision_answer():
    # A path that is public only under a non-default answer (OD-7 public:
    # KiRoom; OD-8 curated: CHANGELOG.md; OD-9 public: the Slack bridge) is
    # scanned too, since any answer may be the one that ships.
    gated = ["neptune_memory/kiroom.py", "CHANGELOG.md", "agent-bridge-for-slack/README.md"]
    try:
        import ci.sync.paths  # noqa: F401
    except ImportError:
        assert public_files(gated) == sorted(gated)  # the published tree
        return
    assert public_files(gated + ["edition/PATHS"]) == sorted(gated)


def test_no_account_id_in_a_public_file():
    files = public_files(_tracked())
    assert len(files) > 100, f"only {len(files)} public files: the scan would pass vacuously"
    found = []
    for rel in files:
        path = ROOT / rel
        if not path.is_file() or path.is_symlink():
            continue
        text = path.read_bytes().decode("utf-8", "replace")
        found += [f"{rel}:{line}: {acct}" for line, acct in account_ids(text)]
    assert found == [], "AWS account ids in public files:\n" + "\n".join(found)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
