# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""tests/public_lint.py: the hosted default-deny public-lint scan (design 5.3
"Defence in depth").

Every value that would be a finding is built at run time from pieces, so
this file is itself clean under the scan. Each rule has a planted-bad
fixture that only that rule reports, and a mutation witness: with that one
rule switched off, the same fixture is clean, so the rule is what catches
it.
"""

import importlib.util
import itertools
import os
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("nm_public_lint", ROOT / "tests" / "public_lint.py")
pl = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pl)
WORKFLOW = ROOT / ".github" / "workflows" / "public-lint.yml"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests.fleet_env import require_git, run_git  # noqa: E402

# Bad values, assembled so that no literal sits in this file.
CORP = "corp" + "-intra" + ".com"  # a host nobody allowed
DIGITS12 = "4" + "8" * 10 + "1"
GRAPH = "g-" + "q7w8e9r0t1"
ENTITY = "D-" + "1a2b3c4d"
ENTITY12 = "S-" + "1a2b3c4d5e6f"
CR = "CR-" + "1234567"
EMAIL = "person" + "@" + CORP
USER = "/home/" + "jdoe" + "/src"
ALIAS = "zquux" + "dev"

BAD = {
    "host": f"see https://wiki.{CORP}/page\n",
    "email": f"contact {EMAIL}\n",
    "user": f"cd {USER}\n",
    "account-id": f"account {DIGITS12}\n",
    "graph-id": f"graph {GRAPH} in us-east-1\n",
    "entity-id": f"decided in {ENTITY}\n",
    "cr-id": f"fixed in {CR}\n",
    "alias": f"ask {ALIAS} about it\n",
}

GOOD = (
    "Docs: https://docs.aws.amazon.com/neptune-analytics/latest/userguide/ and\n"
    "https://github.com/example/neptune-memory/issues and pip from https://pypi.org/simple\n"
    "Commits as id+name@users.noreply.github.com; mail test@example.com.\n"
    "Endpoint neptune-graph.us-east-1.amazonaws.com, bind 127.0.0.1:8080, http://localhost:9\n"
    "A path /home/user/project and /Users/alice/x; module.attr and setup.sh and pkg@3.12.\n"
    "Account 123456789012 is a placeholder; so is g-example001.\n"
    "Synthetic ids D-0000f010, scope/S-00001a2b, S-0000f00acafe and EV-0000beef.\n"
    "s3://my-bucket/key is a bucket, not a host; https://${HOST}/x is a template.\n"
)


@pytest.fixture(scope="module")
def allow():
    return pl.load_allow(ROOT / "tests" / "public-lint.allow")


def _rules(findings):
    return {f.rule for f in findings}


def _off(monkeypatch, allow, rule):
    """Switch exactly one rule off; return the allow object to scan with."""
    if rule in pl.PATTERNS:
        monkeypatch.setattr(pl, "PATTERNS", {k: v for k, v in pl.PATTERNS.items() if k != rule})
        return allow
    if rule == "host":
        monkeypatch.setattr(type(allow), "host_ok", lambda self, h: True)
    elif rule == "email":
        monkeypatch.setattr(type(allow), "email_ok", lambda self, d: True)
    elif rule == "user":
        monkeypatch.setattr(pl, "_USER_PATH", pl.re.compile(r"(?!x)x"))
    elif rule == "alias":
        monkeypatch.setattr(pl, "_alias_re", lambda aliases: None)
    return allow


# --- good and bad fixtures ---------------------------------------------------


def test_good_fixture_is_clean(allow):
    assert pl.scan_text("good.md", GOOD, allow, aliases=(ALIAS,)) == []


@pytest.mark.parametrize("rule", sorted(BAD))
def test_each_bad_fixture_is_reported_by_its_rule_only(allow, rule):
    found = pl.scan_text("bad.md", BAD[rule], allow, aliases=(ALIAS,))
    assert _rules(found) == {rule}, found
    assert all(f.line == 1 for f in found)


@pytest.mark.parametrize("rule", sorted(BAD))
def test_mutation_witness_rule_off_fixture_passes(allow, monkeypatch, rule):
    allow = _off(monkeypatch, allow, rule)
    assert pl.scan_text("bad.md", BAD[rule], allow, aliases=(ALIAS,)) == []


def test_every_rule_has_a_fixture():
    assert set(BAD) == set(pl.RULES) - {"too-large"}


def test_default_deny_any_unlisted_host(allow):
    # Not an internal-looking name at all: still a finding until listed.
    dot = "."
    for line in (f"https://brand-new-site{dot}org/x", f"ssh://git.somewhere{dot}io/r",
                 f"git@forge.example-x{dot}net:o/r", f"plain mention of mirror.unlisted{dot}dev here",
                 "http://[2001:db8:" + ":1]/"):
        assert "host" in _rules(pl.scan_text("f", line, allow)), line


def test_internal_host_shapes(allow):
    amzn = ".amazon" + ".com"
    for host in ("code" + amzn, "mid" + "way-auth" + amzn, "w" + amzn,
                 "docs.hub" + ".amazon" + ".dev", "build" + ".corp", "x" + ".a2z" + ".com"):
        for line in (f"see https://{host}/x", f"bare {host} mention", f"git@{host}:pkg/x"):
            found = pl.scan_text("f", line, allow)
            assert [f.value for f in found if f.rule == "host"] == [host], (host, line)


def test_amazon_address_is_an_email_finding(allow):
    domain = "amazon" + ".com"
    found = pl.scan_text("f", "author someone" + "@" + domain + "\n", allow)
    assert [(f.rule, f.value) for f in found] == [("email", domain)]


def test_copyright_legal_name_is_exempt_only_in_that_form(allow):
    dot = "."
    holder = "Amazon" + dot + "com, Inc."
    assert pl.scan_text("f", f"# Copyright {holder} or its affiliates.\n", allow) == []
    # Any other form of the domain is still a host finding.
    domain = "amazon" + dot + "com"
    for line in (f"see https://{holder}", f"bare {domain}, Inc. lowercase",
                 f"bare Amazon{dot}com mention", f"x.{holder} prefixed"):
        assert "host" in _rules(pl.scan_text("f", line, allow)), line


def test_copyright_legal_name_is_not_a_host(allow):
    # The NOTICE copyright line names the company, not a host.
    name = "Amazon" + ".com"
    line = f"Copyright {name}, Inc. or its affiliates. All Rights Reserved."
    assert pl.scan_text("NOTICE", line, allow) == []
    # Anything else with that name is still a host or e-mail finding.
    host = "amazon" + ".com"
    for bad in (f"see {name} for details", f"{name}, Inc", f"{host}, Inc.",
                f"https://{name}, Inc.", f"www.{name}, Inc.", f"x.{name}, Inc.",
                f"{name}.io, Inc."):
        assert pl.scan_text("f", bad, allow), bad
    found = pl.scan_text("f", "mail someone@" + name + ", Inc.", allow)
    assert [f.rule for f in found] == ["email"]


def test_whole_address_allow_is_that_address_only(allow, tmp_path):
    domain = "amazon" + ".com"
    coc = "opensource-codeofconduct" + "@" + domain
    # The repository allow file names exactly these public community entries.
    assert allow.addresses == {coc}
    assert "aws.github.io" in allow.hosts
    assert pl.scan_text("f", f"contact {coc} or https://aws.github.io/code-of-conduct\n", allow) == []
    # Neither the domain nor another address at it is allowed.
    for other in ("someone" + "@" + domain, "opensource-codeofconduct" + "@corp." + domain,
                  "x" + coc):
        found = pl.scan_text("f", f"mail {other}\n", allow)
        assert _rules(found) == {"email"}, other
    assert not allow.email_ok(domain)
    # A wildcard or malformed whole address is rejected.
    for line in ("email *@" + domain + "  # x", "email a@@b.com  # x"):
        p = tmp_path / "allow"
        p.write_text(line + "\n")
        with pytest.raises(pl.LintError):
            pl.load_allow(p)


def test_allowed_suffix_covers_subdomains_only(allow):
    assert pl.scan_text("f", "https://bedrock-runtime.us-west-2.amazonaws.com/x", allow) == []
    assert "host" in _rules(pl.scan_text("f", "https:" + "//amazonaws.com.evil-x" + ".org/x", allow))


def test_graph_id_inside_an_allowed_endpoint_is_still_flagged(allow):
    found = pl.scan_text("f", f"https://{GRAPH}.us-east-1.neptune-graph.amazonaws.com/x", allow)
    assert _rules(found) == {"graph-id"}


def test_value_allow_is_exact(allow):
    assert pl.scan_text("f", "account 123456789012", allow) == []
    assert _rules(pl.scan_text("f", "account 12345678901" + "3", allow)) == {"account-id"}


def test_pattern_boundaries(allow):
    # 13 digits, an id inside a longer token and a hex hash are not hits.
    for text in ("1" * 13, "x" + DIGITS12, f"{GRAPH}x", "sha " + "ab" * 32, "D-1a2b3c4dz", "CR-12"):
        assert pl.scan_text("f", text, allow) == [], text
    assert _rules(pl.scan_text("f", ENTITY12, allow)) == {"entity-id"}


def test_reserved_synthetic_forms_are_exempt_by_shape(allow):
    """One reserved form per rule, the same as the production ruleset's
    (research-staging/gate/build_prod_ruleset.py): an entity id whose hex
    starts 0000, and a graph id g-example + 3 base-36 characters."""
    for text in ("D-0000f010", "T-00000001", "S-0000f00acafe", "CN-0000c0de",
                 "EV-0000beef", "AN-00000001", "g-example001", "g-examplez9a"):
        assert pl.scan_text("f", text, allow) == [], text
    assert pl.is_synthetic("entity-id", "PR-0000abcd")
    assert pl.is_synthetic("graph-id", "g-example004")


def test_near_misses_of_the_synthetic_forms_are_findings(allow):
    # A zero nibble short, a zero elsewhere, or a graph id that only
    # resembles the reserved prefix.
    for text, rule in (("D-000" + "a1234", "entity-id"), ("T-a0000" + "123", "entity-id"),
                       ("S-0001" + "f00acafe", "entity-id"), ("EV-1a2b" + "3c4d", "entity-id"),
                       ("AN-dead" + "beef", "entity-id"), ("g-exampx" + "e001", "graph-id"),
                       ("g-xexampl" + "e12", "graph-id")):
        assert _rules(pl.scan_text("f", text, allow)) == {rule}, text


# --- files -------------------------------------------------------------------


def test_file_names_are_scanned(tmp_path, allow):
    name = f"notes-{CR}.md"
    (tmp_path / name).write_text("clean\n")
    found = pl.scan(tmp_path, [name], allow)
    assert [(f.rule, f.line) for f in found] == [("cr-id", 0)]


def test_binary_is_scanned_by_name_only_and_large_file_is_a_finding(tmp_path, allow, monkeypatch):
    (tmp_path / "blob.bin").write_bytes(b"\0" + CR.encode())
    assert pl.scan(tmp_path, ["blob.bin"], allow) == []
    monkeypatch.setattr(pl, "MAX_BYTES", 10)
    (tmp_path / "big.txt").write_text("x" * 11)
    assert _rules(pl.scan(tmp_path, ["big.txt"], allow)) == {"too-large"}


def test_symlink_target_is_scanned(tmp_path, allow):
    os.symlink(USER, tmp_path / "link")
    assert _rules(pl.scan(tmp_path, ["link"], allow)) == {"user"}


def test_tracked_files_and_cli_exit_codes(tmp_path, capsys):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "public-lint.allow").write_text("host example.org  # docs\n")
    (repo / "a.md").write_text("https://example.org/\n")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    run_git(["init", "-q"], cwd=repo, env=env, check=True)
    run_git(["add", "-A"], cwd=repo, env=env, check=True)
    assert pl.tracked_files(repo) == ["a.md", "tests/public-lint.allow"]
    assert pl.main(["--root", str(repo)]) == 0
    (repo / "b.md").write_text(BAD["host"])
    run_git(["add", "b.md"], cwd=repo, env=env, check=True)
    assert pl.main(["--root", str(repo)]) == 1
    assert "b.md:1: host:" in capsys.readouterr().out
    empty = tmp_path / "empty"
    (empty / "tests").mkdir(parents=True)
    (empty / "tests" / "public-lint.allow").write_text("")
    run_git(["init", "-q"], cwd=empty, env=env, check=True)
    assert pl.main(["--root", str(empty)]) == 2  # nothing to scan is not clean


# --- the allow file and the alias list ---------------------------------------


@pytest.mark.parametrize("line", ["host example.org", "host example.org #", "hosts example.org  # x",
                                  "host a b  # x", "host *.org  # too wide"])
def test_allow_file_rejects_malformed_entries(tmp_path, line):
    p = tmp_path / "allow"
    p.write_text(line + "\n")
    with pytest.raises(pl.LintError):
        pl.load_allow(p)


def test_repository_allow_file_parses_and_lists_no_internal_host(allow):
    text = (ROOT / "tests" / "public-lint.allow").read_text()
    for line in text.splitlines():
        if line.strip() and not line.startswith("#"):
            assert "  # " in line and line.split("#", 1)[1].strip(), line
    for name in (*allow.hosts, *allow.host_suffixes, *allow.emails):
        corp = "amazon" + ".com"
        assert corp not in name or name.endswith("aws." + corp), name
        assert not name.endswith((".amazon" + ".dev", "a2z" + ".com", ".corp", corp)) or "aws" in name, name


def test_alias_list(tmp_path, allow):
    p = tmp_path / "aliases"
    p.write_text("# private\n" + ALIAS + "\n")
    assert pl.load_aliases(str(p)) == (ALIAS,)
    assert pl.load_aliases(None) == ()
    p.write_text("# nothing\n")
    with pytest.raises(pl.LintError):
        pl.load_aliases(str(p))
    with pytest.raises(pl.LintError):
        pl.load_aliases(str(tmp_path / "missing"))
    # Word boundaries: an alias inside a longer word is not a hit.
    assert pl.scan_text("f", "x" + ALIAS + "y", allow, aliases=(ALIAS,)) == []


# --- the workflow ------------------------------------------------------------


def test_workflow_runs_the_scan_with_no_secrets():
    doc = yaml.safe_load(WORKFLOW.read_text())
    assert doc["permissions"] == {}
    (job,) = doc["jobs"].values()
    assert job["permissions"] == {"contents": "read"}
    runs = [s.get("run", "") for s in job["steps"]]
    assert any("python -P -m pytest -q -p no:cacheprovider tests/public_lint.py" in r for r in runs)
    triggers = doc[True] if True in doc else doc["on"]
    assert "pull_request" in triggers and "merge_group" in triggers
    assert "secrets." not in WORKFLOW.read_text()


def test_workflow_passes_the_hosted_policy():
    sys.path.insert(0, str(ROOT / "test" / "ci"))
    try:
        import test_hosted_install_pinned as hip
    finally:
        sys.path.pop(0)
    report = hip._scan()
    assert "public-lint.yml" in report and report["public-lint.yml"].steps >= 1
    bad = [v for v in hip._violations(report) if "public-lint" in str(v)]
    assert bad == [], bad


# --- the public file set -----------------------------------------------------
#
# The hosted check (``test_public_tree_is_clean`` in tests/public_lint.py)
# scans a published checkout, so an internal lane never runs it, and
# public-export-check runs only test/ci and test/edition_contract inside the
# export. These tests are under test/ci, so both the internal lanes (on the
# files the classifier calls public) and every public-export-check case (on
# the whole export) run the same scan, before anything reaches GitHub.


def _tracked():
    require_git()  # pl.tracked_files runs git ls-files
    try:
        return pl.tracked_files(ROOT)
    except pl.LintError:
        pytest.skip("not a git checkout")


def _classifier():
    """``(od_params, paths)`` of the export classifier, or None in a tree
    that has none (the published tree)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from ci.sync import od_params
        from ci.sync import paths as classifier
    except ImportError:
        return None
    return od_params, classifier


def _public_files(paths):
    """The paths published under any open-decision answer; every path in a
    tree with no export classifier (the published tree)."""
    found = _classifier()
    if found is None:
        return sorted(paths)
    od_params, classifier = found
    keys = sorted(od_params.ALLOWED)
    out = set()
    for answers in itertools.product(*(od_params.ALLOWED[k] for k in keys)):
        internal, public = classifier.effective_globs(ROOT, dict(zip(keys, answers)))
        out |= set(classifier.classify(list(paths), internal, public).public)
    return sorted(out)


def test_public_file_set_passes_public_lint():
    """Every file the export would publish passes the hosted scan, so a
    finding fails here and in public-export-check, not first on GitHub."""
    files = [p for p in _public_files(_tracked()) if Path(ROOT, p).exists()]
    assert len(files) > 100, f"only {len(files)} public files: the scan would pass vacuously"
    found = pl.scan(ROOT, files=files, aliases=pl.load_aliases(os.environ.get(pl.ALIASES_ENV)))
    assert not found, f"{len(found)} public-lint findings:\n" + "\n".join(f.format() for f in found[:200])


# Between two words of the companion name: nothing (CamelCase), one of
# ``_ - .``, a string piece closing and the next opening (``" + "``, ``"\n
# "``), or a backslash line continuation. Spaces alone do not join, so prose
# that uses the same words is not a hit.
_COMPANION_SEP = r"""(?:[_.\-]|['"]\s*(?:\+\s*)?['"]|\\\r?\n)*"""


def _companion_re(name):
    """A case-insensitive pattern for ``name`` (snake case) in any spelling a
    file could use to reach it. It does not start inside a lower-case word
    (``xfoo``) unless the name starts a CamelCase word there (``MyFoo``),
    and does not end inside one (``fooian``)."""
    words = [re.escape(w) for w in name.split("_")]
    first = words[0]
    lead = rf"(?:(?<![A-Za-z0-9])|(?<=[A-Za-z0-9])(?=(?-i:{first[0].upper()})))"
    return re.compile(lead + _COMPANION_SEP.join(words) + r"(?!(?-i:[a-z0-9]))", re.IGNORECASE)


def test_no_public_file_names_the_internal_companion():
    """No published file names the internal companion package. Its name is
    known only where the classifier is (the internal tree), so a public file
    that needs to reach it must find it without naming it."""
    if _classifier() is None:
        pytest.skip("no export classifier: the published tree does not know the name")
    from ci.sync.export_tree import COMPANION
    rx = _companion_re(COMPANION)
    hits = []
    for rel in _public_files(_tracked()):
        if rx.search(rel):
            hits.append(f"{rel} (path)")
        p = Path(ROOT, rel)
        if p.is_symlink() or not p.is_file():
            continue
        text = p.read_bytes().decode("utf-8", "replace")
        for m in rx.finditer(text):
            hits.append(f"{rel}:{text.count(chr(10), 0, m.start()) + 1}")
    assert not hits, hits


def _companion_spellings():
    """``(positives, negatives)`` built from the companion name at run time,
    so this file does not carry it. Positives are the spellings a file could
    use to reach the package; negatives are ordinary text near the same words
    that must not count."""
    from ci.sync.export_tree import COMPANION
    a, b, c = COMPANION.split("_")
    camel = a.capitalize() + b.capitalize() + c.capitalize()
    positives = [
        COMPANION,
        f"{a}-{b}-{c}",
        f"{a}.{b}.{c}",
        camel,
        COMPANION.upper(),
        f"pkg = My{camel}Client",
        f"from {COMPANION}.plugin import x",
        f'name = "{a}_{b}" + "_{c}"',
        f'name = ("{a}_{b}"\n        "_{c}")',
        f"name = '{a}-{b}' '-{c}'",
        f'name = "{a}_{b}_\\\n{c}"',
    ]
    negatives = [
        f"{a} {b} {c}",
        f"{a.capitalize()} {b}. {c.capitalize()} hosts the graph.",
        f"{a}_{b}_{c}ian",
        f"x{a}_{b}_{c}",
        f"{a}_{b}",
        f"{camel}ish",
        f'("{a}", "{b}", "{c}")',
    ]
    return positives, negatives


def test_companion_matcher_catches_spellings_without_false_positives():
    """The companion scan catches the name in any case, across ``_``, ``-``,
    ``.``, CamelCase, a line break and adjacent string pieces, and does not
    flag ordinary words."""
    if _classifier() is None:
        pytest.skip("no export classifier: the published tree does not know the name")
    from ci.sync.export_tree import COMPANION
    rx = _companion_re(COMPANION)
    positives, negatives = _companion_spellings()
    missed = [s for s in positives if not rx.search(s)]
    flagged = [s for s in negatives if rx.search(s)]
    assert not missed and not flagged, {"missed": missed, "false_positive": flagged}
