# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governance and legal file checks.

* The SPDX id of the LICENSE text equals the ``LICENSE`` parameter
  (Apache-2.0 default) recorded as ``spdx`` in ``.license-hashes``.
  ``integrations/kirocrew/app.json`` ``license`` is empty until the IP
  review records evidence; after that it equals the SPDX id.
* LICENSE and NOTICE equal the sha256 values in ``.license-hashes``, or the
  value is ``pending`` until the IP review closes. ``pending`` is allowed in
  the tree but refuses an export to a public target.
* Before the IP review, LICENSE and NOTICE may be absent (owner decision
  2026-11-03, since superseded: both are now in the tree, and their hashes
  stay ``pending`` until the review); an absent file must still be
  ``pending``.
* A change to ``.license-hashes`` names the IP-review or OSPO approval (a
  link is optional): in the file itself once a hash is recorded, and in the
  PR description when a PR changes the file. A file that still records
  nothing (every hash and the evidence ``pending``, the default LICENSE
  parameter) needs neither.
* The shipped dependency closure (runtime plus the non-dev extras) passes the
  licence policy: no strong copyleft, every licence identifiable, and every
  weak-copyleft dependency attributed in NOTICE.
* Public governance files carry no internal design identifiers.

Every check is a pure function exercised on synthetic inputs first, so a
broken checker cannot pass vacuously on the real tree.
"""

import hashlib
import importlib.metadata as md
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LICENSE = ROOT / "LICENSE"
NOTICE = ROOT / "NOTICE"
HASHES = ROOT / ".license-hashes"
APP_JSON = ROOT / "integrations" / "kirocrew" / "app.json"
PYPROJECT = ROOT / "pyproject.toml"

# The LICENSE parameter. Its value lives in .license-hashes; this is
# only the default the design recommends.
DEFAULT_SPDX = "Apache-2.0"

HASHED_FILES = ("LICENSE", "NOTICE")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PENDING = "pending"

# Distinctive text of each licence this project may ship under.
LICENSE_SIGNATURES = {
    "Apache-2.0": re.compile(
        r"Apache License\s+Version 2\.0, January 2004.*END OF TERMS AND CONDITIONS",
        re.S,
    ),
    "MIT": re.compile(r"Permission is hereby granted, free of charge, to any person"),
}

# Until the IP review closes, app.json must not declare a licence: its
# "license" is empty (owner decision 2026-11-03, replacing the earlier
# owner placeholder). The export to a public target still refuses, because
# .license-hashes is pending (ci/sync/license_gate.py).
LICENSE_UNSET = ""
# The earlier placeholder form is no longer accepted in app.json.
LICENSE_PLACEHOLDER = "<<OWNER-TEXT-REQUIRED:license>>"
PLACEHOLDER_RE = re.compile(r"^<<OWNER-TEXT-REQUIRED:[a-z0-9-]+>>$")

# Public files may not carry internal design identifiers: open-decision ids,
# task ids, graph ids, requirement ids or design section references.
DESIGN_ID_RE = re.compile(
    r"\bOD-[0-9]+\b"
    r"|\bT[0-9]{2,3}[a-z]?\b"
    r"|\b[DIP]-[0-9a-f]{8}\b"
    r"|\bR[0-9]{1,3}\b"
    r"|\bdesign\s*§"
)
PUBLIC_GOVERNANCE_FILES = (
    "LICENSE",
    "NOTICE",
    ".license-hashes",
    "integrations/kirocrew/app.json",
    "test/ci/test_governance_files.py",
)

# Evidence is a line naming the IP review or OSPO approval. A link is optional:
# the approval record itself may be internal, and an internal URL must not be
# published.
EVIDENCE_RE = re.compile(r"(?i)\b(ip[ -]?review|ospo)\b[^\n]*\b(approv\w*|closed|record\w*)\b")


# --- helpers ----------------------------------------------------------------


def detect_spdx(text):
    found = [spdx for spdx, sig in LICENSE_SIGNATURES.items() if sig.search(text)]
    return found[0] if len(found) == 1 else None


def parse_hashes(text):
    """Parse ``.license-hashes``: ``key value`` lines, ``#`` comments.

    Duplicate or unknown keys and missing required keys raise ValueError.
    """
    allowed = {"spdx", "evidence", *HASHED_FILES}
    out = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ValueError(f"line {n}: expected 'key value': {raw!r}")
        key, value = parts[0], parts[1].strip()
        if key not in allowed:
            raise ValueError(f"line {n}: unknown key {key!r}")
        if key in out:
            raise ValueError(f"line {n}: duplicate key {key!r}")
        out[key] = value
    missing = allowed - set(out)
    if missing:
        raise ValueError(f"missing keys: {sorted(missing)}")
    return out


def app_license_problems(app_license, spdx, evidence):
    """app.json ``license`` is empty until the IP review records evidence,
    and the LICENSE SPDX id after it."""
    if evidence == PENDING:
        if app_license != LICENSE_UNSET:
            return [
                f"app.json license {app_license!r} must be empty "
                "until the IP review closes"
            ]
        return []
    if app_license != spdx:
        return [f"app.json license {app_license!r} != LICENSE {spdx!r}"]
    return []


def absent_problems(record, present):
    """LICENSE and NOTICE may be absent only before the IP review closes.

    LICENSE (Apache-2.0) and NOTICE are now in the tree; the owner decision
    of 2026-11-03 to keep both out of the private repository is superseded.
    The rule still tolerates their absence before the review closes.
    ``present`` maps each name in ``HASHED_FILES`` to whether the file
    exists. An absent file is allowed only while its hash, the evidence and
    the SPDX parameter are still the pre-review values; a recorded hash or
    evidence with a missing file is an error. The license rule
    (``ci/sync/license_gate.py``) still refuses a public target or a release
    tag without both files.
    """
    problems = []
    for name in HASHED_FILES:
        if present[name]:
            continue
        if record[name] != PENDING:
            problems.append(f"{name} is absent but its hash is recorded")
    if not all(present.values()):
        if record["evidence"] != PENDING:
            problems.append("LICENSE or NOTICE is absent but evidence is recorded")
        if record["spdx"] != DEFAULT_SPDX:
            problems.append(
                f"LICENSE is absent; the parameter {record['spdx']!r} cannot be "
                "checked against its text"
            )
    return problems


def _present():
    return {n: (ROOT / n).is_file() for n in HASHED_FILES}


def design_id_hits(text):
    """Lines of ``text`` that carry an internal design identifier."""
    return [
        f"{n}: {line.strip()}"
        for n, line in enumerate(text.splitlines(), 1)
        if DESIGN_ID_RE.search(line)
    ]


def hash_problems(record, contents):
    """Each hashed file must be ``pending`` or equal its recorded sha256."""
    problems = []
    for name in HASHED_FILES:
        want = record[name]
        if want == PENDING:
            continue
        if not SHA256_RE.match(want):
            problems.append(f"{name}: {want!r} is neither 'pending' nor a sha256")
            continue
        have = hashlib.sha256(contents[name]).hexdigest()
        if have != want:
            problems.append(f"{name}: sha256 {have} != recorded {want}")
    return problems


def records_nothing(record):
    """Whether ``.license-hashes`` makes no approval claim: both hashes and
    the evidence are exactly ``pending`` and the LICENSE parameter is the
    default. Any other value, including a malformed one, counts as recorded."""
    return record["spdx"] == DEFAULT_SPDX and all(
        record[k] == PENDING for k in (*HASHED_FILES, "evidence")
    )


def evidence_problems(record, changed, pr_body):
    """A recorded hash needs an evidence link in the file; a PR that changes
    ``.license-hashes`` needs one in its description, unless the file still
    records nothing (``records_nothing``), as in the initial export."""
    problems = []
    recorded = any(record[n] != PENDING for n in HASHED_FILES)
    if recorded and not EVIDENCE_RE.search(record["evidence"]):
        problems.append(
            "a hash is recorded but 'evidence' does not name an IP-review/OSPO approval"
        )
    if changed and not records_nothing(record):
        if pr_body is None:
            problems.append(
                ".license-hashes changed but no PR description is available to check"
            )
        elif not EVIDENCE_RE.search(pr_body):
            problems.append(
                ".license-hashes changed but the PR description has no "
                "IP-review/OSPO approval"
            )
    return problems


STRONG_COPYLEFT = re.compile(
    r"(?i)(\bA?GPL\b|GNU (Affero )?General Public|\bSSPL\b|Server Side Public"
    r"|\bOSL\b|\bEUPL\b|Commons Clause|\bCC-BY-NC|\bBUSL\b|Business Source)"
)
WEAK_COPYLEFT = re.compile(
    r"(?i)(\bLGPL\b|GNU Lesser|GNU Library|\bMPL\b|Mozilla Public|\bEPL\b"
    r"|Eclipse Public|\bCDDL\b)"
)
PERMISSIVE = re.compile(
    r"(?i)(\bMIT\b|\bMIT-0\b|\bBSD\b|BSD-[0-9]-Clause|\bApache\b|Apache-2\.0"
    r"|\bISC\b|\bPSF\b|Python Software Foundation|\bZlib\b|\bUnlicense\b"
    r"|\bCC0\b|Public Domain)"
)


def classify_licence(alternatives):
    """Return ``permissive``, ``weak``, ``strong`` or ``unknown``.

    ``alternatives`` are the licence strings a distribution declares (SPDX
    expression terms, the License field, licence classifiers). Several
    alternatives mean a choice (dual licensing), so the most permissive one
    that is identifiable wins.
    """
    rank = {"permissive": 0, "weak": 1, "strong": 2}
    best = None
    for alt in alternatives:
        # A weak-copyleft name contains "General Public" (LGPL), so test weak
        # before strong.
        if WEAK_COPYLEFT.search(alt):
            kind = "weak"
        elif STRONG_COPYLEFT.search(alt):
            kind = "strong"
        elif PERMISSIVE.search(alt):
            kind = "permissive"
        else:
            continue
        if best is None or rank[kind] < rank[best]:
            best = kind
    return best or "unknown"


def licence_alternatives(meta):
    alts = []
    expr = meta.get("License-Expression")
    if expr:
        alts += [t.strip(" ()") for t in re.split(r"\s+OR\s+", expr)]
    lic = (meta.get("License") or "").strip()
    # A long License field is a pasted licence text; its first line names it.
    if lic and lic.upper() != "UNKNOWN":
        alts.append(lic.splitlines()[0][:200])
    for c in meta.get_all("Classifier") or []:
        if c.startswith("License ::"):
            alts.append(c)
    return alts


def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def dependency_closure(root, extras):
    """Installed distributions reachable from ``root`` with ``extras``.

    A distribution reached again with new extras is re-walked for them.
    Returns ``({norm_name: distribution}, [missing requirement names])``.
    """
    from packaging.requirements import Requirement

    seen = {}
    walked = set()
    missing = []
    stack = [(root, tuple(extras))]
    while stack:
        name, exs = stack.pop()
        key = _norm(name)
        try:
            dist = seen.get(key) or md.distribution(name)
        except md.PackageNotFoundError:
            missing.append(name)
            continue
        seen[key] = dist
        for ex in ("",) + tuple(exs):
            if (key, ex) in walked:
                continue
            walked.add((key, ex))
            for raw in dist.requires or []:
                req = Requirement(raw)
                if req.marker is not None and not req.marker.evaluate({"extra": ex}):
                    continue
                if req.marker is None and ex:
                    continue  # unconditional deps were walked with ex == ""
                stack.append((req.name, tuple(req.extras)))
    return seen, missing


def policy_problems(deps, notice_text):
    """``deps`` maps a distribution name to its licence alternatives."""
    problems = []
    for name, alts in sorted(deps.items()):
        kind = classify_licence(alts)
        if kind == "strong":
            problems.append(f"{name}: strong copyleft {alts}")
        elif kind == "unknown":
            problems.append(f"{name}: licence not identifiable from metadata {alts}")
        elif kind == "weak" and not re.search(
            rf"(?im)^.*\b{re.escape(name)}\b", notice_text
        ):
            problems.append(f"{name}: weak copyleft {alts} not attributed in NOTICE")
    return problems


def _shipped_extras():
    import tomllib

    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    extras = data["project"].get("optional-dependencies", {})
    # dev is test tooling and is never shipped.
    return sorted(e for e in extras if e != "dev")


def _git(*args):
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )


def _changed_in_pr():
    """Whether this PR changes ``.license-hashes`` and the PR body.

    The base comes from NM_LICENSE_BASE_REF or, on GitHub, GITHUB_BASE_REF.
    Outside a PR (no base) the file is treated as unchanged; the
    synthetic cases in the test still exercise the rule.
    """
    base = os.environ.get("NM_LICENSE_BASE_REF")
    if not base and os.environ.get("GITHUB_BASE_REF"):
        base = "origin/" + os.environ["GITHUB_BASE_REF"]
    body = os.environ.get("NM_PR_BODY")
    event = os.environ.get("GITHUB_EVENT_PATH")
    if body is None and event and os.path.exists(event):
        with open(event, encoding="utf-8") as f:
            body = ((json.load(f).get("pull_request") or {}).get("body")) or ""
    if not base:
        return False, body
    diff = _git("diff", "--name-only", f"{base}...HEAD", "--", ".license-hashes")
    if diff.returncode != 0:
        pytest.fail(f"cannot diff against base {base!r}: {diff.stderr.strip()}")
    return bool(diff.stdout.strip()), body


# --- tests ------------------------------------------------------------------


def test_app_json_license_is_placeholder_until_review():
    # The detector itself: one licence each, nothing for other text.
    apache = "Apache License\n  Version 2.0, January 2004\n...\nEND OF TERMS AND CONDITIONS\n"
    assert detect_spdx(apache) == "Apache-2.0"
    if LICENSE.is_file():
        assert detect_spdx(LICENSE.read_text(encoding="utf-8")) is not None
    assert detect_spdx("All rights reserved.") is None
    assert detect_spdx("Permission is hereby granted, free of charge, to any person") == "MIT"
    # The rule on synthetic inputs: empty until the review, then the SPDX id.
    assert PLACEHOLDER_RE.match(LICENSE_PLACEHOLDER)
    assert app_license_problems(LICENSE_UNSET, "Apache-2.0", PENDING) == []
    assert app_license_problems(LICENSE_PLACEHOLDER, "Apache-2.0", PENDING)
    assert app_license_problems("Apache-2.0", "Apache-2.0", PENDING)
    assert app_license_problems(LICENSE_UNSET, "Apache-2.0", "IP review https://x/1")
    assert app_license_problems(LICENSE_PLACEHOLDER, "Apache-2.0", "IP review https://x/1")
    assert app_license_problems("Apache-2.0", "Apache-2.0", "IP review https://x/1") == []
    assert app_license_problems("MIT", "Apache-2.0", "IP review https://x/1")
    # Absent LICENSE/NOTICE: allowed only before the review.
    both = {"LICENSE": True, "NOTICE": True}
    none = {"LICENSE": False, "NOTICE": False}
    pend = {"spdx": DEFAULT_SPDX, "evidence": PENDING, "LICENSE": PENDING, "NOTICE": PENDING}
    ev = "IP review https://x/1"
    assert absent_problems(pend, both) == []
    assert absent_problems(pend, none) == []
    assert absent_problems(pend, {"LICENSE": True, "NOTICE": False}) == []
    assert absent_problems({**pend, "NOTICE": "a" * 64}, none)
    assert absent_problems({**pend, "evidence": ev}, none)
    assert absent_problems({**pend, "spdx": "MIT"}, none)
    assert absent_problems({**pend, "LICENSE": "a" * 64, "evidence": ev}, both) == []

    record = parse_hashes(HASHES.read_text(encoding="utf-8"))
    present = _present()
    problems = absent_problems(record, present)
    assert not problems, "\n".join(problems)
    app = json.loads(APP_JSON.read_text(encoding="utf-8"))
    if present["LICENSE"]:
        spdx = detect_spdx(LICENSE.read_text(encoding="utf-8"))
        assert record["spdx"] == spdx, (
            f"LICENSE parameter {record['spdx']!r} != LICENSE text {spdx!r}"
        )
    else:
        spdx = record["spdx"]  # absent_problems pinned it to the default
    problems = app_license_problems(app["license"], spdx, record["evidence"])
    assert not problems, "\n".join(problems)
    # Until the IP review records otherwise, the parameter holds the default.
    assert spdx == DEFAULT_SPDX or record["evidence"] != PENDING


def test_public_governance_files_carry_no_design_ids():
    # Fixtures are assembled so this file does not match its own rule.
    for bad in ("see OD" + "-2", "task T" + "30", "T" + "14b", "D" + "-2af09f4c",
                "I" + "-860983b2", "P" + "-0123abcd", "(R" + "9)", "design " + "§5.9"):
        assert design_id_hits(bad), bad
    for ok in ("Apache-2.0", "MPL-2.0", "sha256", "IP review", "TODO", "OSPO"):
        assert design_id_hits(ok) == [], ok

    hits = {}
    present = _present()
    for rel in PUBLIC_GOVERNANCE_FILES:
        if rel in present and not present[rel]:
            continue  # absent before the IP review; test_app_json_* checks that
        found = design_id_hits((ROOT / rel).read_text(encoding="utf-8"))
        if found:
            hits[rel] = found
    assert not hits, "\n".join(f"{k}:{h}" for k, v in hits.items() for h in v)


def test_license_and_notice_match_license_hashes_or_pending():
    good = {"LICENSE": b"a", "NOTICE": b"b"}
    sha_a = hashlib.sha256(b"a").hexdigest()
    base = {"spdx": "Apache-2.0", "evidence": PENDING}
    assert hash_problems({**base, "LICENSE": PENDING, "NOTICE": PENDING}, good) == []
    assert hash_problems({**base, "LICENSE": sha_a, "NOTICE": PENDING}, good) == []
    assert hash_problems({**base, "LICENSE": "0" * 64, "NOTICE": PENDING}, good)
    assert hash_problems({**base, "LICENSE": "TODO", "NOTICE": PENDING}, good)
    with pytest.raises(ValueError):
        parse_hashes("spdx Apache-2.0\nLICENSE pending\n")  # NOTICE, evidence missing
    with pytest.raises(ValueError):
        parse_hashes("spdx A\nspdx B\nLICENSE pending\nNOTICE pending\nevidence pending\n")

    record = parse_hashes(HASHES.read_text(encoding="utf-8"))
    present = _present()
    problems = absent_problems(record, present)
    assert not problems, "\n".join(problems)
    # An absent file is pending (absent_problems), so hash_problems skips it.
    contents = {n: (ROOT / n).read_bytes() for n in HASHED_FILES if present[n]}
    if present["NOTICE"]:
        assert contents["NOTICE"].strip(), "NOTICE is empty"
    problems = hash_problems(record, contents)
    assert not problems, "\n".join(problems)


def test_license_hashes_change_carries_evidence_link():
    pend = {"spdx": "Apache-2.0", "evidence": PENDING, "LICENSE": PENDING, "NOTICE": PENDING}
    rec = {**pend, "LICENSE": "a" * 64}
    link = "IP review closed: https://example.org/review/1"
    assert evidence_problems(pend, changed=False, pr_body=None) == []
    assert evidence_problems(rec, changed=False, pr_body=None)  # recorded, no link
    assert evidence_problems({**rec, "evidence": link}, changed=False, pr_body=None) == []
    assert evidence_problems({**rec, "evidence": "https://example.org"}, False, None)
    # No link: naming the approval is enough.
    assert evidence_problems({**rec, "evidence": "IP review approved"}, False, None) == []
    assert evidence_problems({**rec, "evidence": "IP review"}, False, None)
    assert evidence_problems({**rec, "evidence": "IP review approved"}, changed=True,
                             pr_body="Records the hashes; IP review approved.") == []
    # A PR that changes a file with a recorded value needs the link; a file
    # that records nothing does not (test_license_hashes_pending_change_*).
    rec_ev = {**rec, "evidence": link}
    assert evidence_problems(rec_ev, changed=True, pr_body="bump hashes")
    assert evidence_problems(rec_ev, changed=True, pr_body=None)
    assert evidence_problems(rec_ev, changed=True, pr_body="OSPO approval https://example.org/x") == []
    assert evidence_problems(pend, changed=True, pr_body="OSPO approval https://example.org/x") == []

    record = parse_hashes(HASHES.read_text(encoding="utf-8"))
    changed, body = _changed_in_pr()
    problems = evidence_problems(record, changed, body)
    assert not problems, "\n".join(problems)


_PEND = {"spdx": DEFAULT_SPDX, "evidence": PENDING, "LICENSE": PENDING, "NOTICE": PENDING}
_OSPO = "OSPO record https://example.org/ospo/1"


@pytest.mark.parametrize(
    "record, pr_body, ok",
    [
        # A file that records nothing makes no approval claim, so a PR that
        # adds or changes it needs no link (e.g. the initial export PR).
        pytest.param(_PEND, "Initial export", True, id="all-pending-no-link"),
        pytest.param(_PEND, None, True, id="all-pending-no-body"),
        # Any recorded value still needs the link in the PR description.
        pytest.param({**_PEND, "LICENSE": "a" * 64}, "bump hashes", False,
                     id="recorded-hash-no-link"),
        pytest.param({**_PEND, "NOTICE": "b" * 64, "evidence": _OSPO}, "bump hashes",
                     False, id="recorded-hash-link-in-file-only"),
        pytest.param({**_PEND, "LICENSE": "a" * 64, "evidence": _OSPO},
                     "OSPO approval https://example.org/ospo/1", True,
                     id="recorded-hash-ospo-link"),
        # Malformed or unknown values are not pending.
        pytest.param({**_PEND, "LICENSE": "TODO"}, "x", False, id="hash-todo"),
        pytest.param({**_PEND, "NOTICE": "Pending"}, "x", False, id="hash-case-variant"),
        pytest.param({**_PEND, "LICENSE": "pending!"}, "x", False, id="hash-suffixed"),
        pytest.param({**_PEND, "evidence": "TBD"}, "x", False, id="evidence-tbd"),
        pytest.param({**_PEND, "evidence": "PENDING"}, None, False, id="evidence-upper"),
        # A changed LICENSE parameter is a recorded value too.
        pytest.param({**_PEND, "spdx": "MIT"}, "x", False, id="spdx-not-default"),
    ],
)
def test_license_hashes_pending_change_needs_no_link(record, pr_body, ok):
    problems = evidence_problems(record, changed=True, pr_body=pr_body)
    assert (problems == []) is ok, problems


def test_dependency_licences_pass_policy():
    assert classify_licence(["MIT"]) == "permissive"
    assert classify_licence(["License :: OSI Approved :: GNU General Public License v3 (GPLv3)"]) == "strong"
    assert classify_licence(["AGPL-3.0-only"]) == "strong"
    assert classify_licence(["LGPL-2.1-or-later"]) == "weak"
    assert classify_licence(["MPL-2.0"]) == "weak"
    assert classify_licence(["GPL-2.0-only", "MIT"]) == "permissive"  # dual licence
    assert classify_licence(["UNKNOWN thing"]) == "unknown"
    assert policy_problems({"x": ["GPL-3.0"]}, "")
    assert policy_problems({"y": ["MPL-2.0"]}, "")
    assert policy_problems({"y": ["MPL-2.0"]}, "y, MPL-2.0") == []

    extras = _shipped_extras()
    closure, missing = dependency_closure("neptune-memory", extras)
    assert not missing, (
        f"not installed (install the package with extras {extras}): {missing}"
    )
    closure.pop("neptune-memory", None)
    assert "certifi" in closure, "dependency walk did not reach a known dependency"
    deps = {k: licence_alternatives(d.metadata) for k, d in closure.items()}
    if NOTICE.is_file():
        problems = policy_problems(deps, NOTICE.read_text(encoding="utf-8"))
    else:
        # NOTICE absent (allowed only before the IP review): strong
        # copyleft and unidentifiable licences still fail; weak-copyleft
        # attribution is checked once NOTICE exists, which the license rule
        # requires before any public push or release tag.
        record = parse_hashes(HASHES.read_text(encoding="utf-8"))
        assert record["NOTICE"] == PENDING, "NOTICE is absent but its hash is recorded"
        problems = [p for p in policy_problems(deps, "")
                    if "not attributed in NOTICE" not in p]
    assert not problems, "\n".join(problems)
