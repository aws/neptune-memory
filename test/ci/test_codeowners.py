# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""CODEOWNERS gives one maintainer team, never a bot, the protected paths.

Code-owner review is the control on the files that decide what CI runs and
what the project ships: the workflows and everything else under ``.github/``,
the action and dependency lockfiles, the build and test configuration
(``Makefile``, ``pyproject.toml``, ``setup.*``, every ``conftest.py`` and
``pytest.ini``, the test harness, ``bin/setup``, ``hooks/``), the test
registry and everything that reads or enforces it (``tests/``: the count
gate, the registry library, generator and schema, the generated lane
selections, the tool locks and installers; ``test/ci/``: the CI policy
tests; ``test/test_all.py``), ``RESERVED_PATHS``, the public-tree marker
``.nm-public-export`` (setup.py builds a tree with no edition/ and no ci/
only when it is present, and a commit that removes it stops the public
clone from building), and the governance files
(LICENSE, NOTICE, ``.license-hashes``, SECURITY.md, CODE_OF_CONDUCT.md,
CONTRIBUTING.md and CODEOWNERS itself).

The set of enforcers is also derived from the code: every tracked file that
names the registry, its floors or its checker (``ENFORCER_TOKENS``) must be
owned, so a new enforcer outside the listed directories fails this test
until it is owned.

The owner is a single team, the ``CODEOWNERS_TEAM`` parameter: an
``@org/team`` handle in the organisation that owns the repository. It is
never a bot, an app or an individual account, because an automated approval
would then satisfy code-owner review. ``NM_CODEOWNERS_TEAM`` overrides the
default, so a fork or a changed team name is a one-value change that this
test then checks the file against.

GitHub applies the LAST matching CODEOWNERS line, so each protected path is
checked against the line that actually decides its owner, not against the
first line that mentions it. A later line with a different owner, or with no
owner at all, would silently take the path away from the team.

Every check is a pure function exercised on synthetic files first, so a broken
checker cannot pass vacuously on the real tree.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import repo_identity  # noqa: E402

CODEOWNERS = ROOT / ".github" / "CODEOWNERS"

# The CODEOWNERS_TEAM parameter. The org is the repository's own; the team
# slug is the default the project ships with and is set when the team is
# created in the organisation.
DEFAULT_CODEOWNERS_TEAM = f"@{repo_identity.GITHUB_ORG}/neptune-memory"


def codeowners_team(environ=None):
    env = os.environ if environ is None else environ
    return (env.get("NM_CODEOWNERS_TEAM") or "").strip() or DEFAULT_CODEOWNERS_TEAM


# GitHub's own CODEOWNERS size limit; a larger file is ignored entirely.
MAX_BYTES = 3 << 20

# Representative paths for each protected pattern. Each must be owned by the
# team, including paths that do not exist yet (a new workflow, a new
# conftest.py in a new directory), because CODEOWNERS is a pattern file.
PROTECTED_PATHS = (
    # .github/**
    ".github/CODEOWNERS",
    ".github/pull_request_template.md",
    ".github/workflows/ci.yml",
    ".github/workflows/new-workflow.yml",
    ".github/ISSUE_TEMPLATE/bug.yml",
    ".github/dependabot.yml",
    ".github/actions/setup/action.yml",
    # lockfiles and build configuration
    "actions.lock",
    "Makefile",
    "pyproject.toml",
    "uv.lock",
    "setup.py",
    "setup.cfg",
    # **/conftest.py and **/pytest.ini, at any depth
    "conftest.py",
    "test/conftest.py",
    "integrations/kirocrew/test/conftest.py",
    "a/new/dir/conftest.py",
    "pytest.ini",
    "test/pytest.ini",
    "a/new/dir/pytest.ini",
    # every other file pytest reads configuration from, at any depth (T258)
    ".pytest.ini",
    "test/.pytest.ini",
    "pytest.toml",
    "test/pytest.toml",
    ".pytest.toml",
    "a/new/dir/.pytest.toml",
    "tox.ini",
    "test/tox.ini",
    "test/setup.cfg",
    "integrations/kirocrew/test/pyproject.toml",
    # a module named like the trusted shard's counting plugin, at any depth
    "nm_exec_proof.py",
    "test/nm_exec_proof.py",
    # harness, setup and hooks
    "test/harness.py",
    "bin/setup",
    "hooks/stop",
    "hooks/userPromptSubmit",
    "hooks/new/nested/hook.py",
    # registry, tools lock, reserved paths, and the public-tree marker
    # setup.py requires before it builds a public tree
    "tests/registry.toml",
    "tests/tools.lock",
    "RESERVED_PATHS",
    ".nm-public-export",
    # what reads and enforces the registry and its floors
    "tests/count_gate.py",
    "tests/registry_lib.py",
    "tests/registry_gen.py",
    "tests/registry.schema.json",
    "tests/exec_proof.py",
    "tests/check_generated.py",
    "tests/harness_parity.py",
    "tests/generated/trusted_shards.json",
    "tests/generated/unit_h_matrix.json",
    "tests/generated/new_selection.json",
    "tests/install_tools.py",
    "tests/hosted-dev.lock",
    "tests/a_new_enforcer.py",
    "test/ci/test_count_gate.py",
    "test/ci/test_codeowners.py",
    "test/ci/a_new_policy_test.py",
    "test/ci/fixtures/parity/registry.toml",
    "test/test_all.py",
    # governance files
    "LICENSE",
    "NOTICE",
    ".license-hashes",
    "SECURITY.md",
    "CODE_OF_CONDUCT.md",
    "CONTRIBUTING.md",
)

# Tracked files matching these regexes must be owned too, so a real file the
# list above does not name (another conftest.py, a new hook) is still checked.
PROTECTED_TREE_RES = tuple(re.compile(p) for p in (
    r"^\.github/",
    r"(^|/)conftest\.py$",
    r"(^|/)pytest\.ini$",
    r"(^|/)\.?pytest\.(ini|toml)$",
    r"(^|/)(tox\.ini|setup\.cfg|pyproject\.toml)$",
    r"(^|/)nm_exec_proof\.py$",
    r"^hooks/",
    r"^setup\.[^/]+$",
    r"^tests/",
    r"^test/ci/",
    r"^test/test_all\.py$",
))

# A file whose content names one of these reads or enforces the test
# registry or its floors (wave-6 1b review M8). Documentation (``*.md``) is
# not an enforcer.
ENFORCER_TOKENS = (
    "min_executed",
    "registry.toml",
    "registry_lib",
    "registry.schema",
    "count_gate",
    "tests/generated/",
)
_DOC_SUFFIXES = (".md",)

# Owner handles: @org/team, @user, or an email address.
TEAM_RE = re.compile(r"^@([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/([A-Za-z0-9_.-]+)$")
USER_RE = re.compile(r"^@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")
# A handle that names an automated account: GitHub Apps (``[bot]``), or a
# login or team slug that reads as a bot, a machine user or an automation.
BOT_RE = re.compile(r"(?i)(\[bot\]|(^|[^a-z])(bots?|robots?|automation|machines?|"
                    r"ci|actions|apps?|dependabot|renovate|github-actions)([^a-z]|$))")

# Public file: no internal design identifiers (task, decision, requirement
# ids, design section references).
DESIGN_ID_RE = re.compile(
    r"\bOD-[0-9]+\b|\bT[0-9]{2,3}[a-z]?\b|\b[DIP]-[0-9a-f]{8}\b|\bR[0-9]{1,3}\b|§"
)


# --- parser and matcher (GitHub CODEOWNERS semantics) ------------------------


def parse(text):
    """``[(line_number, pattern, [owners])]`` in file order.

    ``#`` starts a comment unless escaped. A line with a pattern and no owner
    is kept: GitHub treats it as "no owner", which un-owns the path.
    """
    rules = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"(?<!\\)#.*$", "", raw).strip()
        if not line:
            continue
        parts = line.split()
        rules.append((n, parts[0], parts[1:]))
    return rules


def _pattern_re(pattern):
    """Translate a CODEOWNERS pattern (gitignore rules) to a regex.

    A leading ``/`` or any inner ``/`` anchors the pattern at the root; a
    pattern with no slash but a trailing one matches at any depth. A trailing
    ``/`` or ``/**`` matches everything below a directory. ``*`` does not cross
    ``/``; ``**/`` matches zero or more directories.
    """
    p = pattern
    anchored = p.startswith("/") or "/" in p.rstrip("/")
    p = p.lstrip("/")
    directory = p.endswith("/")
    p = p.rstrip("/")
    out, i = [], 0
    while i < len(p):
        if p.startswith("**/", i):
            out.append(r"(?:.*/)?")
            i += 3
        elif p.startswith("/**", i) and i + 3 == len(p):
            out.append(r"/.*")
            i += 3
        elif p.startswith("**", i):
            out.append(r".*")
            i += 2
        elif p[i] == "*":
            out.append(r"[^/]*")
            i += 1
        elif p[i] == "?":
            out.append(r"[^/]")
            i += 1
        else:
            out.append(re.escape(p[i]))
            i += 1
    body = "".join(out)
    prefix = "^" if anchored else r"^(?:.*/)?"
    # A pattern names a path or anything below it (a directory pattern
    # requires the "below" part).
    suffix = r"/.*$" if directory else r"(?:/.*)?$"
    return re.compile(prefix + body + suffix)


def owners_of(rules, path):
    """The owners GitHub assigns ``path``: the last matching rule's owners,
    or ``None`` when no rule matches."""
    decided = None
    for _, pattern, owners in rules:
        if _pattern_re(pattern).match(path):
            decided = owners
    return decided


def owner_problems(owner, team):
    """Why ``owner`` is not an acceptable code owner (empty list if it is)."""
    problems = []
    if BOT_RE.search(owner):
        problems.append(f"{owner!r} names a bot or automation")
    if owner != team:
        if TEAM_RE.match(owner):
            problems.append(f"{owner!r} is not the CODEOWNERS team {team!r}")
        elif USER_RE.match(owner):
            problems.append(f"{owner!r} is an individual account, not a team")
        elif EMAIL_RE.match(owner):
            problems.append(f"{owner!r} is an email owner, not a team")
        else:
            problems.append(f"{owner!r} is not a valid owner handle")
    return problems


def coverage_problems(text, paths, team):
    """Every path must be decided by a rule whose only owner is ``team``."""
    rules = parse(text)
    problems = []
    for path in paths:
        owners = owners_of(rules, path)
        if owners is None:
            problems.append(f"{path}: no CODEOWNERS rule")
        elif not owners:
            problems.append(f"{path}: the deciding rule has no owner")
        elif owners != [team]:
            detail = [p for o in owners for p in owner_problems(o, team)]
            problems.append(f"{path}: owners {owners} != [{team!r}] ({'; '.join(detail)})")
    return problems


def file_problems(text, team, org=None):
    """Whole-file checks: every rule owned by exactly the team, no bot.

    ``org`` is the organisation the team must belong to (default: the
    repository's own)."""
    org = repo_identity.GITHUB_ORG if org is None else org
    problems = []
    if not TEAM_RE.match(team):
        problems.append(f"CODEOWNERS_TEAM {team!r} is not an @org/team handle")
    elif TEAM_RE.match(team).group(1).lower() != org.lower():
        problems.append(f"CODEOWNERS_TEAM {team!r} is not in org {org!r}")
    for n, pattern, owners in parse(text):
        if not owners:
            problems.append(f"line {n}: {pattern} has no owner")
        for owner in owners:
            problems += [f"line {n}: {p}" for p in owner_problems(owner, team)]
    if len(text.encode("utf-8")) > MAX_BYTES:
        problems.append("CODEOWNERS is larger than GitHub's limit")
    return problems


def _tracked_protected():
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True,
                             capture_output=True).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return sorted(p for p in out.split("\0")
                  if p and any(rx.search(p) for rx in PROTECTED_TREE_RES))


def enforcers(contents):
    """The paths in ``contents`` (``{path: text}``) that read or enforce the
    registry: any non-documentation file naming an ``ENFORCER_TOKENS``
    entry."""
    return sorted(p for p, text in contents.items()
                  if not p.endswith(_DOC_SUFFIXES) and any(t in text for t in ENFORCER_TOKENS))


def _published(paths):
    """The paths this tree's export would publish under any open-decision
    answer, in a checkout that carries the export classifier; every path in
    a tree that does not (the published tree)."""
    try:
        import itertools

        from ci.sync import od_params
        from ci.sync import paths as classifier
    except ImportError:
        return list(paths)
    keys = sorted(od_params.ALLOWED)
    out = set()
    for answers in itertools.product(*(od_params.ALLOWED[k] for k in keys)):
        internal, public = classifier.effective_globs(ROOT, dict(zip(keys, answers)))
        report = classifier.classify(list(paths), internal, public)
        out |= set(report.public)
    return sorted(out)


def _tracked_enforcers():
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True,
                             capture_output=True).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    contents = {}
    for p in _published([p for p in out.split("\0") if p]):
        path = ROOT / p
        if path.is_file() and not path.is_symlink():
            contents[p] = path.read_text(encoding="utf-8", errors="replace")
    return enforcers(contents)


# --- the checker on synthetic files -------------------------------------------

ORG = "acme"
TEAM = "@acme/maintainers"
GOOD = """\
# maintainers own the protected paths
/.github/                  @acme/maintainers
**/conftest.py             @acme/maintainers
/hooks/                    @acme/maintainers
/setup.*                   @acme/maintainers
/LICENSE                   @acme/maintainers
"""


@pytest.mark.parametrize("pattern,path,match", [
    ("/.github/", ".github/workflows/ci.yml", True),
    ("/.github/", ".github", False),
    ("/.github/", "x/.github/a", False),
    (".github/", "x/.github/a", True),
    ("/.github/**", ".github/a/b", True),
    ("**/conftest.py", "conftest.py", True),
    ("**/conftest.py", "a/b/conftest.py", True),
    ("**/conftest.py", "a/b/conftest.pyc", False),
    ("/setup.*", "setup.py", True),
    ("/setup.*", "setup.cfg", True),
    ("/setup.*", "x/setup.py", False),
    ("/LICENSE", "LICENSE", True),
    ("/LICENSE", "LICENSE.md", False),
    ("/LICENSE", "x/LICENSE", False),
    ("/bin/setup", "bin/setup", True),
    ("/bin/setup", "bin/setup-other", False),
    ("/hooks/", "hooks/a/b.py", True),
    ("Makefile", "sub/Makefile", True),
])
def test_pattern_matcher(pattern, path, match):
    assert bool(_pattern_re(pattern).match(path)) is match


def test_checker_passes_good_file():
    paths = [".github/workflows/x.yml", "a/conftest.py", "hooks/stop", "setup.py", "LICENSE"]
    assert coverage_problems(GOOD, paths, TEAM) == []
    assert file_problems(GOOD, TEAM, ORG) == []


def test_checker_flags_missing_path():
    assert coverage_problems(GOOD, ["uv.lock"], TEAM) == ["uv.lock: no CODEOWNERS rule"]


def test_checker_applies_last_match():
    # A later, narrower line takes .github/workflows away from the team.
    for later in ("/.github/workflows/  @acme/ci-bot",
                  "/.github/workflows/  @someone",
                  "/.github/workflows/"):
        text = GOOD + later + "\n"
        problems = coverage_problems(text, [".github/workflows/ci.yml"], TEAM)
        assert problems and problems[0].startswith(".github/workflows/ci.yml:"), later
        # Paths the later line does not match keep the team.
        assert coverage_problems(text, [".github/CODEOWNERS"], TEAM) == []
        assert file_problems(text, TEAM, ORG)


@pytest.mark.parametrize("owner", [
    "@acme/release-bot", "@dependabot", "@github-actions[bot]", "@acme/ci",
    "@acme/automation", "@kiro-bot", "@acme/robots",
])
def test_checker_flags_bot_owner(owner):
    text = f"/.github/  {owner}\n"
    assert any("bot or automation" in p for p in file_problems(text, owner, ORG))
    assert coverage_problems(text, [".github/x"], TEAM)


@pytest.mark.parametrize("owner,why", [
    ("@alice", "individual account"),
    ("alice@example.com", "email owner"),
    ("@other/maintainers", "not the CODEOWNERS team"),
    ("maintainers", "not a valid owner handle"),
])
def test_checker_flags_non_team_owner(owner, why):
    text = f"/LICENSE  {owner}\n"
    assert any(why in p for p in file_problems(text, TEAM, ORG))


def test_checker_flags_extra_co_owner():
    # A second owner on the line lets that owner's approval satisfy review.
    text = "/LICENSE  @acme/maintainers @alice\n"
    assert coverage_problems(text, ["LICENSE"], TEAM)
    assert file_problems(text, TEAM, ORG)


def test_checker_flags_team_outside_org():
    # The default org is the repository's, so an acme team is refused.
    assert file_problems("/LICENSE @acme/maintainers\n", TEAM)
    team = f"@{repo_identity.GITHUB_ORG}/maintainers"
    assert file_problems(f"/LICENSE {team}\n", team) == []


def test_comment_and_escape_handling():
    rules = parse("# c\n\n/a  @acme/maintainers  # trailing\n/b\\#c @acme/maintainers\n")
    assert [(p, o) for _, p, o in rules] == [
        ("/a", ["@acme/maintainers"]), ("/b\\#c", ["@acme/maintainers"])]


def test_enforcer_selection_on_synthetic_files():
    contents = {
        "tests/count_gate.py": "floor = entry['min_executed']\n",
        "tools/new_gate.py": "load('tests/registry.toml')\n",
        "lib/uses_lib.py": "from tests import registry_lib\n",
        "x/selection.json": '{"source": "tests/generated/unit_h_matrix.json"}\n',
        "CONTRIBUTING.md": "min_executed is the floor\n",
        "src/app.py": "print('hello')\n",
    }
    assert enforcers(contents) == ["lib/uses_lib.py", "tests/count_gate.py", "tools/new_gate.py",
                                   "x/selection.json"]
    # A new enforcer outside the owned directories is not owned by GOOD.
    assert coverage_problems(GOOD, ["tools/new_gate.py"], TEAM) == ["tools/new_gate.py: no CODEOWNERS rule"]


def test_parameter_override():
    assert codeowners_team({}) == DEFAULT_CODEOWNERS_TEAM
    assert codeowners_team({"NM_CODEOWNERS_TEAM": " @aws/x "}) == "@aws/x"
    assert codeowners_team({"NM_CODEOWNERS_TEAM": ""}) == DEFAULT_CODEOWNERS_TEAM


# --- the real file ------------------------------------------------------------


@pytest.fixture(scope="module")
def text():
    assert CODEOWNERS.is_file(), ".github/CODEOWNERS is missing"
    return CODEOWNERS.read_text(encoding="utf-8")


def test_every_listed_path_owned_by_team_never_a_bot(text):
    team = codeowners_team()
    assert coverage_problems(text, PROTECTED_PATHS, team) == []
    assert file_problems(text, team) == []


def test_every_tracked_protected_file_owned_by_team(text):
    tracked = _tracked_protected()
    # The tree has tracked files under .github/ and conftest.py files, so an
    # empty selection means the selection is broken, not that all is owned.
    assert any(p.startswith(".github/") for p in tracked)
    assert any(p.endswith("conftest.py") for p in tracked)
    assert coverage_problems(text, tracked, codeowners_team()) == []


def test_every_registry_enforcer_owned_by_team(text):
    found = _tracked_enforcers()
    # The count gate and the registry library are enforcers in every tree,
    # so an empty selection means the selection is broken.
    assert "tests/count_gate.py" in found and "tests/registry_lib.py" in found, found
    assert coverage_problems(text, found, codeowners_team()) == []


def test_codeowners_names_one_team(text):
    owners = {o for _, _, os_ in parse(text) for o in os_}
    assert owners == {codeowners_team()}


def test_codeowners_carries_no_design_identifiers(text):
    hits = [f"{n}: {line}" for n, line in enumerate(text.splitlines(), 1)
            if DESIGN_ID_RE.search(line)]
    assert hits == []
