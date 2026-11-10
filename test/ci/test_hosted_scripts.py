# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The hosted check scripts under ``.github/scripts/`` (T55; design 5.2, 5.3,
5.5, 5.8, 7.7; R3, R9, R27; threats T23, T27).

The scripts run on GitHub-hosted runners in the public tree, so they use the
standard library only and import nothing from ``ci/`` or ``edition/`` (both
are internal roots absent from the public tree). Each exits 0 clean, 1 on
findings and 2 when it cannot decide (fail-closed), like the gate.

- ``public_lint.py``: public generic patterns only (secret formats, the
  12-digit account-id shape, hosts under the ``amazon`` com domain other
  than the public AWS web, and the ``a2z`` domain) over the lines a PR adds and the paths
  it adds, so forks see red in seconds (design 5.3). It never prints a match.
- ``reserved_paths.py``: refuses a PR that adds a file at a path
  ``RESERVED_PATHS`` reserves, reading the list from the PR's BASE commit so
  the PR cannot edit its own check (design 5.2, 7.7).
- ``no_gitlinks.py``: refuses a tree with a gitlink or ``.gitmodules``
  (design 5.2, r3-se N15).
- ``changelog_field.py``: the PR body's ``CHANGELOG:`` field must be filled
  unless the ``no-changelog`` label is on the PR, applied by a user with
  write, maintain or admin permission (design 5.8, 7.7; the REST lookups
  are faked by ``FakeAPI``).
- ``build_changelog.py``: builds release notes from merged PRs' fields and
  authors as a workflow artifact; it never writes the repository (5.8).

Every repository here is a throwaway git repository under ``tmp_path``.
Values the patterns are meant to catch are assembled at run time, so this
file and the scripts themselves pass ``public_lint`` (last section).
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / ".github" / "scripts"
GLOB_CASES = ROOT / "test" / "ci" / "fixtures" / "reserved_paths" / "glob_cases.json"
SCRIPT_NAMES = ("public_lint", "reserved_paths", "no_gitlinks", "changelog_field",
                "build_changelog")

# Assembled so no literal sample sits in this file (see module docstring).
ACCOUNT = "1234" + "5678" + "9012"
CORP_HOST = "code." + "amazon" + ".com"
A2Z_HOST = "w." + "a2z" + ".com"
AKID = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
PEM = "-----" + "BEGIN RSA " + "PRIVATE KEY" + "-----"
GH_TOKEN = "gh" + "p_" + "a" * 36
SLACK_TOKEN = "xo" + "xb-" + "1234567890-abcdefghij"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"hosted_{name}", SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def lint():
    return _load("public_lint")


@pytest.fixture(scope="module")
def reserved():
    return _load("reserved_paths")


@pytest.fixture(scope="module")
def gitlinks():
    return _load("no_gitlinks")


@pytest.fixture(scope="module")
def field():
    return _load("changelog_field")


@pytest.fixture(scope="module")
def builder():
    return _load("build_changelog")


def _env(home):
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Synth Author",
        "GIT_AUTHOR_EMAIL": "synth@example.invalid",
        "GIT_COMMITTER_NAME": "Synth Author",
        "GIT_COMMITTER_EMAIL": "synth@example.invalid",
    }


class Repo:
    """A throwaway repository; ``base`` is its first commit."""

    def __init__(self, root, home, files=None):
        self.root, self.home = root, home
        root.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.write("README.md", "hello\n")
        for rel, text in (files or {}).items():
            self.write(rel, text)
        self.base = self.commit("base")

    def git(self, *args, check=True):
        p = subprocess.run(["git", "-C", str(self.root), *args], env=_env(self.home),
                           capture_output=True, text=True)
        if check and p.returncode != 0:
            raise AssertionError(p.stderr)
        return p

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            p.write_bytes(text)
        else:
            p.write_text(text)

    def mv(self, src, dst):
        (self.root / dst).parent.mkdir(parents=True, exist_ok=True)
        self.git("mv", src, dst)

    def commit(self, message="change"):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def repo(tmp_path, home):
    return Repo(tmp_path / "repo", home)


def _run(mod, argv, capsys):
    code = mod.main(argv)
    out = capsys.readouterr()
    return code, out.out, out.err


# --- every script --------------------------------------------------------------


@pytest.mark.parametrize("name", SCRIPT_NAMES)
def test_scripts_use_only_the_standard_library_and_no_internal_root(name):
    """Hosted jobs have the public tree only: ``ci/`` and ``edition/`` are
    reserved, and no third-party package is installed for these jobs."""
    text = (SCRIPTS / f"{name}.py").read_text(encoding="utf-8")
    allowed = set(sys.stdlib_module_names) | {"changelog_field"}
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(("import ", "from ")) and not s.startswith("from __future__"):
            top = s.split()[1].split(".")[0]
            assert top in allowed, (name, s)


@pytest.mark.parametrize("name", ["public_lint", "reserved_paths", "no_gitlinks"])
@pytest.mark.parametrize("bad", ["HEAD", "main", "--output=/tmp/x", "abc123", ""])
def test_git_scripts_refuse_anything_but_full_object_ids(name, bad, repo, capsys):
    mod = _load(name)
    argv = ["--git-dir", str(repo.root / ".git")]
    argv += ["--commit", bad] if name == "no_gitlinks" else ["--base", repo.base, "--head", bad]
    code, out, err = _run(mod, argv, capsys)
    assert code == 2
    assert "input-invalid" in err


# --- reserved-paths ----------------------------------------------------------------


def _reserved_repo(tmp_path, home, text=None):
    if text is None:
        text = (ROOT / "RESERVED_PATHS").read_text(encoding="utf-8")
    return Repo(tmp_path / "rp", home, {"RESERVED_PATHS": text})


def _rp(reserved, r, head, capsys):
    return _run(reserved, ["--git-dir", str(r.root / ".git"), "--base", r.base, "--head", head],
                capsys)


def test_reserved_paths_rejects_ci_foo_yml_and_allows_declared_public_subpath(
        reserved, tmp_path, home, capsys):
    r = _reserved_repo(tmp_path, home)
    r.write("ci/foo.yml", "on: push\n")
    head = r.commit("add ci/foo.yml")
    code, out, _ = _rp(reserved, r, head, capsys)
    assert code == 1
    assert "ci/foo.yml" in out and "ci/**" in out

    # The same file under test/ci/, a public directory (edition/export.d
    # 10-wave1: test/ci/**), is not at the reserved root and passes.
    r2 = _reserved_repo(tmp_path / "two", home)
    r2.write("test/ci/foo.yml", "on: push\n")
    head2 = r2.commit("add test/ci/foo.yml")
    code, out, _ = _rp(reserved, r2, head2, capsys)
    assert code == 0, out


def test_shared_glob_cases_hold_for_the_hosted_matcher(reserved):
    cases = json.loads(GLOB_CASES.read_text(encoding="utf-8"))["cases"]
    assert len(cases) >= 10
    for c in cases:
        assert bool(reserved.matching(c["path"], [c["glob"]])) is c["match"], c


def test_every_published_reserved_glob_compiles(reserved):
    globs = reserved.parse((ROOT / "RESERVED_PATHS").read_text(encoding="utf-8"))
    assert "ci/**" in globs and "edition/**" in globs
    for g in globs:
        reserved.matching("x", [g])


def test_reserved_list_is_read_from_the_base_commit(reserved, tmp_path, home, capsys):
    """A PR cannot unreserve a path by editing RESERVED_PATHS in itself."""
    r = _reserved_repo(tmp_path, home, "ci/**\nConfig\n")
    r.write("RESERVED_PATHS", "Config\n")
    r.write("ci/foo.yml", "x\n")
    head = r.commit("drop ci and add ci/foo.yml")
    code, out, _ = _rp(reserved, r, head, capsys)
    assert code == 1
    assert "ci/foo.yml" in out


def test_rename_or_copy_into_a_reserved_path_fails(reserved, tmp_path, home, capsys):
    r = _reserved_repo(tmp_path, home, "ci/**\n")
    r.write("docs/a.yml", "same content for rename detection\n" * 20)
    r.base = r.commit("more base")
    r.mv("docs/a.yml", "ci/a.yml")
    head = r.commit("rename into ci")
    code, out, _ = _rp(reserved, r, head, capsys)
    assert code == 1
    assert "ci/a.yml" in out


def test_edits_and_deletions_outside_reserved_paths_pass(reserved, tmp_path, home, capsys):
    r = _reserved_repo(tmp_path, home, "ci/**\nConfig\n")
    r.write("README.md", "changed\n")
    r.write("src/Config", "nested, not the root Config\n")
    head = r.commit("edit")
    code, out, _ = _rp(reserved, r, head, capsys)
    assert code == 0, out


@pytest.mark.parametrize("text, reason", [
    (None, "reserved-list-missing"),
    ("# comments only\n\n", "reserved-list-empty"),
    ("ci/**\n!ci/ok/**\n", "reserved-list-invalid"),
    ("ci/**\n/abs/**\n", "reserved-list-invalid"),
    ("ci/**\n../up/**\n", "reserved-list-invalid"),
    ("ci/**\nci/[ab].yml\n", "reserved-list-invalid"),
    ("ci/**\nci//x\n", "reserved-list-invalid"),
])
def test_unusable_reserved_list_exits_2(reserved, tmp_path, home, capsys, text, reason):
    if text is None:
        r = Repo(tmp_path / "none", home)
    else:
        r = _reserved_repo(tmp_path, home, text)
    r.write("ok.txt", "x\n")
    head = r.commit()
    code, out, err = _rp(reserved, r, head, capsys)
    assert code == 2
    assert reason in err
    assert out == ""


# --- public-lint ---------------------------------------------------------------


def _pl(lint, r, head, capsys):
    return _run(lint, ["--git-dir", str(r.root / ".git"), "--base", r.base, "--head", head],
                capsys)


def test_public_lint_flags_synthetic_account_id_shape(lint, repo, capsys):
    repo.write("docs/setup.md", f"Use account {ACCOUNT} for the demo.\n")
    head = repo.commit()
    code, out, _ = _pl(lint, repo, head, capsys)
    assert code == 1
    assert "docs/setup.md:1" in out and "account-id" in out
    assert ACCOUNT not in out  # findings never echo the match

    # Not the shape: 11 or 13 digits, or digits inside a longer token.
    for i, text in enumerate([ACCOUNT[:11], ACCOUNT + "3", "v" + ACCOUNT, ACCOUNT + "abc"]):
        r = Repo(repo.root.parent / f"n{i}", repo.home)
        r.write("docs/n.md", f"value {text}\n")
        code, out, _ = _pl(lint, r, r.commit(), capsys)
        assert code == 0, (text, out)


@pytest.mark.parametrize("sample, category", [
    (AKID, "credential"),
    (PEM, "credential"),
    (GH_TOKEN, "credential"),
    (SLACK_TOKEN, "credential"),
    (f"https://{CORP_HOST}/packages/x", "internal-host"),
    ("see " + "mid" + "way-auth." + "amazon" + ".com", "internal-host"),
    (f"https://{A2Z_HOST}/x", "internal-host"),
    ("a2z" + ".com", "internal-host"),
])
def test_public_lint_flags_each_public_pattern(lint, repo, capsys, sample, category):
    repo.write("notes.txt", f"line one\n{sample}\n")
    code, out, _ = _pl(lint, repo, repo.commit(), capsys)
    assert code == 1
    assert "notes.txt:2" in out and category in out
    assert sample not in out


@pytest.mark.parametrize("sample", [
    "http://aws." + "amazon" + ".com/neptune/memory/vocab#",
    "https:" + "//docs.aws." + "amazon" + ".com/neptune-analytics/",
    "https://example.com/" + ACCOUNT[:6],
    "AK" + "IA" + "short",
])
def test_public_lint_allows_public_aws_web_and_near_misses(lint, repo, capsys, sample):
    repo.write("notes.txt", f"{sample}\n")
    code, out, _ = _pl(lint, repo, repo.commit(), capsys)
    assert code == 0, out


@pytest.mark.parametrize("sample", [
    "notaws." + "amazon" + ".com",
    "aws-internal." + "amazon" + ".com",
    "aws." + "corp." + "amazon" + ".com",
    "aws." + "amazon" + ".com.code." + "amazon" + ".com",
])
def test_public_lint_exempts_only_the_aws_subtree(lint, repo, capsys, sample):
    # Owner decision (wave 6-2 fixes): the aws subdomain stays exempt from the
    # host rule; look-alikes are not.
    repo.write("notes.txt", f"{sample}\n")
    code, out, _ = _pl(lint, repo, repo.commit(), capsys)
    assert code == 1 and "internal-host" in out, sample


@pytest.mark.parametrize("marker", [
    "# public-lint: allow", "# public-lint: ignore", "# noqa", "# nolint",
    "# pragma: allowlist secret", "// lint-allow", "<!-- public-lint-disable -->",
    "# nosec", "# gitleaks:allow",
])
def test_public_lint_has_no_inline_allow_marker(lint, repo, capsys, marker):
    # Owner decision (wave 6-2 fixes): no inline marker exempts a line.
    repo.write("notes.txt", f"{CORP_HOST} {marker}\n{AKID} {marker}\n")
    code, out, _ = _pl(lint, repo, repo.commit(), capsys)
    assert code == 1
    assert "notes.txt:1" in out and "notes.txt:2" in out, out


def test_public_lint_scans_only_added_lines(lint, tmp_path, home, capsys):
    r = Repo(tmp_path / "r", home, {"old.md": f"{CORP_HOST}\nkeep\n"})
    r.write("old.md", f"{CORP_HOST}\nkeep, edited\n")
    code, out, _ = _pl(lint, r, r.commit(), capsys)
    assert code == 0, out


def test_public_lint_scans_added_path_names(lint, repo, capsys):
    repo.write(f"docs/{CORP_HOST}.md", "clean\n")
    code, out, _ = _pl(lint, repo, repo.commit(), capsys)
    assert code == 1
    assert "internal-host" in out
    assert CORP_HOST not in out  # not even through the path


def test_public_lint_scans_a_renamed_file_whole(lint, tmp_path, home, capsys):
    """A rename is scanned as a new file: its content is new at that path."""
    r = Repo(tmp_path / "r", home, {"a/old.md": f"{CORP_HOST}\n" + "filler\n" * 30})
    r.mv("a/old.md", "b/new.md")
    code, out, _ = _pl(lint, r, r.commit(), capsys)
    assert code == 1
    assert "b/new.md:1" in out


def test_public_lint_scans_binary_files(lint, repo, capsys):
    repo.write("img.bin", b"\x00\x01\x02" + AKID.encode() + b"\xff\x00")
    code, out, _ = _pl(lint, repo, repo.commit(), capsys)
    assert code == 1
    assert "img.bin" in out and "credential" in out


def test_public_lint_clean_change_passes(lint, repo, capsys):
    repo.write("src/mod.py", "def f():\n    return 42\n")
    code, out, _ = _pl(lint, repo, repo.commit(), capsys)
    assert code == 0, out


def test_public_lint_files_mode_scans_whole_files(lint, tmp_path, capsys):
    p = tmp_path / "f.txt"
    p.write_text(f"ok\nok\n{ACCOUNT}\n")
    code, out, _ = _run(lint, ["--files", str(p)], capsys)
    assert code == 1
    assert "f.txt:3" in out
    code, _, err = _run(lint, ["--files", str(tmp_path / "missing.txt")], capsys)
    assert code == 2 and "input-unreadable" in err


def test_hosted_scripts_and_this_test_pass_public_lint(lint, capsys):
    files = [str(SCRIPTS / f"{n}.py") for n in SCRIPT_NAMES] + [__file__]
    code, out, _ = _run(lint, ["--files", *files], capsys)
    assert code == 0, out


# --- no-gitlinks -----------------------------------------------------------------


def _gl(gitlinks, r, commit, capsys):
    return _run(gitlinks, ["--git-dir", str(r.root / ".git"), "--commit", commit], capsys)


def test_gitlink_rejected(gitlinks, repo, capsys):
    code, out, _ = _gl(gitlinks, repo, repo.base, capsys)
    assert code == 0, out
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{repo.base},vendor/lib")
    repo.git("commit", "-q", "-m", "add a gitlink")
    head = repo.git("rev-parse", "HEAD").stdout.strip()
    code, out, _ = _gl(gitlinks, repo, head, capsys)
    assert code == 1
    assert "vendor/lib" in out and "gitlink" in out


def test_gitmodules_file_rejected(gitlinks, repo, capsys):
    repo.write(".gitmodules", '[submodule "x"]\n\tpath = x\n\turl = ../x\n')
    code, out, _ = _gl(gitlinks, repo, repo.commit(), capsys)
    assert code == 1
    assert ".gitmodules" in out


def test_this_tree_has_no_gitlinks(gitlinks, capsys):
    p = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True,
                       text=True)
    if p.returncode != 0:
        pytest.skip("not a git checkout")
    code, out, _ = _run(gitlinks, ["--git-dir", str(ROOT / ".git"), "--commit",
                                   p.stdout.strip()], capsys)
    assert code == 0, out


def test_unknown_commit_exits_2(gitlinks, repo, capsys):
    code, _, err = _gl(gitlinks, repo, "0" * 40, capsys)
    assert code == 2 and "range-invalid" in err


# --- CHANGELOG field ---------------------------------------------------------------


TEMPLATE = (ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")


def _event(tmp_path, body, labels=()):
    p = tmp_path / "event.json"
    p.write_text(json.dumps({"pull_request": {
        "number": 7, "body": body, "labels": [{"name": n} for n in labels]}}))
    return p


def _cf(field, tmp_path, capsys, body, labels=()):
    return _run(field, ["--event", str(_event(tmp_path, body, labels))], capsys)


REPO_NAME = "example-org/neptune-memory"


class FakeAPI:
    """The two REST endpoints the label check reads, from canned answers;
    records every path asked for."""

    def __init__(self, roles=None, events=None, status=None):
        self.roles = roles or {}          # login -> role_name (None: omit it)
        self.events = events or []        # issue events, oldest first
        self.status = status or {}        # path prefix -> forced HTTP status
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        for prefix, code in self.status.items():
            if path.startswith(prefix):
                return code, None
        m = re.fullmatch(rf"/repos/{REPO_NAME}/collaborators/([^/]+)/permission", path)
        if m:
            login = m.group(1)
            if login not in self.roles:
                return 404, None
            role = self.roles[login]
            body = {"permission": "write" if role in ("write", "maintain") else role}
            if role is not None:
                body["role_name"] = role
            return 200, body
        m = re.fullmatch(rf"/repos/{REPO_NAME}/issues/7/events\?per_page=100&page=(\d+)", path)
        if m:
            page = int(m.group(1))
            return 200, self.events[(page - 1) * 100:page * 100]
        raise AssertionError(f"unexpected API path {path}")


def _labeled(login, name="no-changelog"):
    return {"event": "labeled", "actor": {"login": login}, "label": {"name": name}}


def _unlabeled(login, name="no-changelog"):
    return {"event": "unlabeled", "actor": {"login": login}, "label": {"name": name}}


def _cf_event(field, tmp_path, capsys, monkeypatch, event, api):
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO_NAME)
    p = tmp_path / "event.json"
    p.write_text(json.dumps(event))
    code = field.main(["--event", str(p)], fetch=api)
    out = capsys.readouterr()
    return code, out.out, out.err


def _pr_event(body="", labels=("no-changelog",), **extra):
    return {"pull_request": {"number": 7, "body": body,
                             "labels": [{"name": n} for n in labels]}, **extra}


def _cf_labeled(field, tmp_path, capsys, monkeypatch, body, login, role):
    """The run a ``labeled`` event for the label triggers, applied by
    ``login`` holding ``role``."""
    event = _pr_event(body, action="labeled", label={"name": "no-changelog"},
                      sender={"login": login})
    return _cf_event(field, tmp_path, capsys, monkeypatch, event, FakeAPI(roles={login: role}))


def test_empty_changelog_field_fails_unless_no_changelog_label(field, tmp_path, capsys,
                                                             monkeypatch):
    # The unedited template has the field and it is empty.
    code, out, _ = _cf(field, tmp_path, capsys, TEMPLATE)
    assert code == 1
    assert "no-changelog" in out
    # The label exempts only when a maintainer applied it (owner decision,
    # wave 6-2 fixes); here the run was triggered by that labeled event.
    code, out, _ = _cf_labeled(field, tmp_path, capsys, monkeypatch, TEMPLATE, "maint", "maintain")
    assert code == 0, out
    code, out, _ = _cf_labeled(field, tmp_path, capsys, monkeypatch, TEMPLATE, "tri", "triage")
    assert code == 1, out
    filled = TEMPLATE.replace("CHANGELOG:", "CHANGELOG: Fix the scope walk for nested epics")
    code, out, _ = _cf(field, tmp_path, capsys, filled)
    assert code == 0, out


@pytest.mark.parametrize("body", [
    None,
    "",
    "no field here",
    "CHANGELOG:   \n\n## Testing\n",
    "CHANGELOG: <!-- a comment -->\n",
    "CHANGELOG: none\n",
    "CHANGELOG: None, docs only\n",
    "CHANGELOG: n/a\n",
    "CHANGELOG: -\n",
    # A placeholder word followed by a separator is still a placeholder
    # (T166 keeps these rejected while it accepts real lines below).
    "CHANGELOG: N/A: docs only\n",
    "CHANGELOG: none (docs)\n",
    "CHANGELOG: NA.\n",
    "CHANGELOG: None - docs only\n",
    "CHANGELOG: n/a; tests only\n",
    "CHANGELOG: None\u2014docs only\n",
    # Wave 7 review L2: any other non-word continuation is a placeholder too.
    # Pre-T166 these were rejected; T166's first regex let them through.
    "CHANGELOG: none!\n",
    "CHANGELOG: N/A?\n",
    "CHANGELOG: n/a!\n",
    "CHANGELOG: None-\n",
    "CHANGELOG: none\u2026\n",
    "CHANGELOG: none...\n",
    "CHANGELOG: NA!!\n",
    "CHANGELOG: None?!\n",
    "CHANGELOG: n/a*\n",
    "CHANGELOG: none -docs\n",
    "CHANGELOG: None--\n",
    "CHANGELOG: n/a/\n",
    "<!-- CHANGELOG: hidden in a comment -->\n",
    "CHANGELOG: one\nCHANGELOG: two\n",
    "CHANGELOG: " + "x" * 400 + "\n",
])
def test_unfilled_or_ambiguous_field_fails(field, tmp_path, capsys, body):
    code, out, _ = _cf(field, tmp_path, capsys, body)
    assert code == 1, body


@pytest.mark.parametrize("body, want", [
    ("CHANGELOG: Add the X option\n", "Add the X option"),
    ("CHANGELOG:\nAdd the X option\n\n## Testing\n", "Add the X option"),
    ("CHANGELOG:\n<!-- hint -->\n  Add the X option  \n", "Add the X option"),
    ("CHANGELOG: Speed up `GraphSearch` <!-- c --> by 2x\n", "Speed up `GraphSearch` by 2x"),
    ("CHANGELOG: Add Y\r\n\r\n", "Add Y"),
    ("CHANGELOG: - Fix X\n", "Fix X"),
    ("CHANGELOG:\n* Nonexistent scope no longer crashes\n", "Nonexistent scope no longer crashes"),
    # T166: real lines that start with a placeholder word are not placeholders.
    ("CHANGELOG: None of the APIs changed; fix ordering\n", "None of the APIs changed; fix ordering"),
    ("CHANGELOG: NA-compatible build\n", "NA-compatible build"),
    ("CHANGELOG: Nonexistent scope no longer crashes\n", "Nonexistent scope no longer crashes"),
    # Wave 7 review L2 keeps T166's real lines accepted.
    ("CHANGELOG: None of the hooks fire twice now\n", "None of the hooks fire twice now"),
    ("CHANGELOG: N/A-safe parsing of dates\n", "N/A-safe parsing of dates"),
    ("CHANGELOG: NAT gateway support for the CI VPC\n", "NAT gateway support for the CI VPC"),
])
def test_field_value_is_parsed(field, body, want):
    assert field.field_value(body) == want


def test_label_is_matched_exactly(field, tmp_path, capsys):
    for labels in (["No-Changelog"], ["no-changelog-please"], ["no changelog"]):
        code, _, _ = _cf(field, tmp_path, capsys, "", labels)
        assert code == 1, labels


@pytest.mark.parametrize("content", ["not json", "[]", '{"pull_request": 3}'])
def test_unreadable_event_exits_2(field, tmp_path, capsys, content):
    p = tmp_path / "event.json"
    p.write_text(content)
    code, _, err = _run(field, ["--event", str(p)], capsys)
    assert code == 2 and "event-invalid" in err


def test_missing_event_exits_2(field, tmp_path, capsys):
    code, _, err = _run(field, ["--event", str(tmp_path / "nope.json")], capsys)
    assert code == 2 and "event-invalid" in err


def test_pr_template_says_only_the_label_exempts():
    # Owner decision (wave 6-2 fixes): only the no-changelog label exempts a
    # PR; the template must not offer "none" as a way out.
    hint = TEMPLATE.split("## CHANGELOG", 1)[1].split("CHANGELOG:", 1)[0]
    flat = " ".join(hint.split())
    assert "Only the no-changelog label" in flat and "exempts" in flat, flat
    assert "does not" in flat, flat
    assert 'or "none" and why' not in TEMPLATE
    contributing = " ".join((ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8").split())
    assert "`none` and why" not in contributing
    assert "Only the `no-changelog` label exempts a PR" in contributing


@pytest.mark.parametrize("role, code", [
    ("admin", 0), ("maintain", 0), ("write", 0),
    ("triage", 1), ("read", 1), ("custom-reviewer", 1),
])
def test_label_counts_only_from_write_or_above(field, tmp_path, capsys, monkeypatch, role, code):
    api = FakeAPI(roles={"someone": role})
    event = _pr_event(action="labeled", label={"name": "no-changelog"},
                      sender={"login": "someone"})
    got, out, err = _cf_event(field, tmp_path, capsys, monkeypatch, event, api)
    assert got == code, (out, err)
    # The triggering labeled event names the applier, so no events lookup.
    assert api.calls == [f"/repos/{REPO_NAME}/collaborators/someone/permission"]
    if code:
        assert "@someone" in out and "does not have write access" in out


def test_label_from_a_non_collaborator_fails(field, tmp_path, capsys, monkeypatch):
    api = FakeAPI(roles={})  # permission endpoint answers 404
    event = _pr_event(action="labeled", label={"name": "no-changelog"},
                      sender={"login": "drive-by"})
    code, out, _ = _cf_event(field, tmp_path, capsys, monkeypatch, event, api)
    assert code == 1 and "@drive-by" in out


@pytest.mark.parametrize("api, why", [
    (FakeAPI(roles={"someone": None}), "no role_name"),
    (FakeAPI(roles={"someone": "write"},
             status={f"/repos/{REPO_NAME}/collaborators/": 500}), "permission API error"),
    (FakeAPI(roles={"someone": "write"},
             status={f"/repos/{REPO_NAME}/collaborators/": 403}), "permission API forbidden"),
])
def test_unknown_permission_fails_closed(field, tmp_path, capsys, monkeypatch, api, why):
    event = _pr_event(action="labeled", label={"name": "no-changelog"},
                      sender={"login": "someone"})
    code, _, err = _cf_event(field, tmp_path, capsys, monkeypatch, event, api)
    assert code == 2 and "label-unverified" in err, why


def test_label_applier_comes_from_issue_events_when_not_the_trigger(
        field, tmp_path, capsys, monkeypatch):
    # An edited or synchronize run carries no label sender, so the latest
    # labeled event for the label names the applier.
    events = [_labeled("maint"), _unlabeled("maint"), _labeled("bug-triager", "bug"),
              _labeled("tri")]
    api = FakeAPI(roles={"maint": "maintain", "tri": "triage"}, events=events)
    code, out, _ = _cf_event(field, tmp_path, capsys, monkeypatch,
                             _pr_event(action="edited"), api)
    assert code == 1 and "@tri" in out, out
    # Same history, but a maintainer re-applied it last.
    api = FakeAPI(roles={"maint": "maintain", "tri": "triage"},
                  events=events + [_unlabeled("tri"), _labeled("maint")])
    code, out, _ = _cf_event(field, tmp_path, capsys, monkeypatch,
                             _pr_event(action="synchronize"), api)
    assert code == 0 and "@maint (maintain)" in out, out


def test_labeled_event_for_another_label_uses_issue_events(field, tmp_path, capsys, monkeypatch):
    # The trigger's sender applied "bug", not the exempting label.
    api = FakeAPI(roles={"maint": "admin", "tri": "triage"}, events=[_labeled("tri")])
    event = _pr_event(action="labeled", label={"name": "bug"}, sender={"login": "maint"})
    code, out, _ = _cf_event(field, tmp_path, capsys, monkeypatch, event, api)
    assert code == 1 and "@tri" in out, out


def test_issue_events_are_paged(field, tmp_path, capsys, monkeypatch):
    noise = [{"event": "commented", "actor": {"login": "x"}}] * 100
    api = FakeAPI(roles={"maint": "write"}, events=noise + [_labeled("maint")])
    code, out, _ = _cf_event(field, tmp_path, capsys, monkeypatch, _pr_event(action="edited"), api)
    assert code == 0, out
    assert any(c.endswith("page=2") for c in api.calls), api.calls


@pytest.mark.parametrize("api", [
    FakeAPI(events=[]),                                       # never labeled
    FakeAPI(events=[{"event": "labeled", "label": {"name": "no-changelog"}}]),  # no actor
    FakeAPI(events=[_labeled("../../x")]),                    # not a login
    FakeAPI(status={f"/repos/{REPO_NAME}/issues/": 502}),     # events unreadable
    FakeAPI(events=[{"event": "commented"}] * 100 * 30),      # past the page cap
])
def test_unknown_applier_fails_closed(field, tmp_path, capsys, monkeypatch, api):
    code, _, err = _cf_event(field, tmp_path, capsys, monkeypatch, _pr_event(action="edited"), api)
    assert code == 2 and "label-unverified" in err


@pytest.mark.parametrize("repo_env", ["", "no-slash", "a/../b", "a/b/c"])
def test_bad_repository_fails_closed(field, tmp_path, capsys, monkeypatch, repo_env):
    api = FakeAPI(roles={"maint": "admin"})
    p = tmp_path / "event.json"
    p.write_text(json.dumps(_pr_event(action="labeled", label={"name": "no-changelog"},
                                      sender={"login": "maint"})))
    monkeypatch.setenv("GITHUB_REPOSITORY", repo_env)
    code = field.main(["--event", str(p)], fetch=api)
    assert code == 2 and api.calls == []


def test_filled_field_needs_no_lookup(field, tmp_path, capsys, monkeypatch):
    def no_api(path):
        raise AssertionError(path)
    code, out, _ = _cf_event(field, tmp_path, capsys, monkeypatch,
                             _pr_event("CHANGELOG: Add the X option\n"), no_api)
    assert code == 0 and "Add the X option" in out


def test_placeholder_does_not_exempt_even_with_untrusted_label(field, tmp_path, capsys, monkeypatch):
    api = FakeAPI(roles={"tri": "triage"})
    event = _pr_event("CHANGELOG: none, docs only\n", action="labeled",
                      label={"name": "no-changelog"}, sender={"login": "tri"})
    code, _, _ = _cf_event(field, tmp_path, capsys, monkeypatch, event, api)
    assert code == 1


@pytest.mark.parametrize("env", [
    {"GITHUB_TOKEN": ""},                                              # no token
    {"GITHUB_TOKEN": "t", "GITHUB_API_URL": "http://api.github.com"},  # not https
])
def test_real_fetch_fails_closed_without_token_or_https(field, tmp_path, capsys, monkeypatch, env):
    def no_network(*a, **k):
        raise AssertionError("no request may be sent")
    monkeypatch.setattr(field.urllib.request, "urlopen", no_network)
    monkeypatch.delenv("GITHUB_API_URL", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO_NAME)
    p = tmp_path / "event.json"
    p.write_text(json.dumps(_pr_event(action="labeled", label={"name": "no-changelog"},
                                      sender={"login": "maint"})))
    code = field.main(["--event", str(p)])
    assert code == 2 and "label-unverified" in capsys.readouterr().err


def test_real_fetch_sends_the_token_to_the_permission_endpoint(field, tmp_path, capsys, monkeypatch):
    seen = []

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"permission": "write", "role_name": "maintain"}).encode()

    def urlopen(req, timeout):
        seen.append((req.full_url, req.get_header("Authorization"), timeout))
        return Resp()

    monkeypatch.setattr(field.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "job-token")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO_NAME)
    p = tmp_path / "event.json"
    p.write_text(json.dumps(_pr_event(action="labeled", label={"name": "no-changelog"},
                                      sender={"login": "maint"})))
    assert field.main(["--event", str(p)]) == 0, capsys.readouterr()
    assert seen == [(f"https://api.github.com/repos/{REPO_NAME}/collaborators/maint/permission",
                     "Bearer job-token", 20)]


# --- release CHANGELOG builder -------------------------------------------------------


def _pr(number, login, body, labels=(), merged_at="2026-11-01T10:00:00Z"):
    return {"number": number, "user": {"login": login}, "body": body,
            "labels": [{"name": n} for n in labels], "merged_at": merged_at}


def _build(builder, tmp_path, capsys, prs, *extra):
    src = tmp_path / "prs.json"
    src.write_text(json.dumps(prs))
    out = tmp_path / "artifact" / "CHANGELOG.md"
    code, stdout, err = _run(builder, ["--prs", str(src), "--version", "1.2.0",
                                       "--out", str(out), *extra], capsys)
    return code, (out.read_text() if out.exists() else None), stdout, err


def test_builder_lists_every_field_with_its_author(builder, tmp_path, capsys):
    prs = [
        _pr(12, "bob", "CHANGELOG: Fix B\n", merged_at="2026-11-02T10:00:00Z"),
        _pr(10, "alice", "CHANGELOG: Add A\n", merged_at="2026-11-01T10:00:00Z"),
        _pr(11, "carol", "", ["no-changelog"]),
        _pr(13, "dependabot[bot]", "CHANGELOG: Bump x\n", merged_at="2026-11-03T10:00:00Z"),
    ]
    code, text, _, err = _build(builder, tmp_path, capsys, prs)
    assert code == 0, err
    lines = [ln for ln in text.splitlines() if ln.startswith("- ")]
    assert lines == ["- Add A (#10, @alice)", "- Fix B (#12, @bob)",
                     "- Bump x (#13, @dependabot[bot])"]
    assert text.startswith("## 1.2.0\n")


def test_builder_fails_on_a_merged_pr_with_no_field_and_no_label(builder, tmp_path, capsys):
    prs = [_pr(10, "alice", "CHANGELOG: Add A\n"), _pr(14, "dave", "CHANGELOG:\n")]
    code, text, stdout, _ = _build(builder, tmp_path, capsys, prs)
    assert code == 1
    assert "#14" in stdout
    assert text is None  # no partial artifact


@pytest.mark.parametrize("login", ["", "bad login", "x;rm", "a" * 50, "-lead"])
def test_builder_refuses_an_unexpected_login(builder, tmp_path, capsys, login):
    code, text, _, err = _build(builder, tmp_path, capsys, [_pr(1, login, "CHANGELOG: X\n")])
    assert code == 2 and "input-invalid" in err
    assert text is None


@pytest.mark.parametrize("content", ["nope", "{}", '[{"number": "1"}]'])
def test_builder_refuses_malformed_input(builder, tmp_path, capsys, content):
    src = tmp_path / "prs.json"
    src.write_text(content)
    code, _, err = _run(builder, ["--prs", str(src), "--version", "1.0.0"], capsys)
    assert code == 2 and "input-invalid" in err


def test_builder_writes_only_the_artifact(builder, tmp_path, capsys, monkeypatch):
    """Artifact only (design 5.8): no git call, nothing written but --out."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append(a))
    code, _, _, _ = _build(builder, tmp_path, capsys, [_pr(1, "alice", "CHANGELOG: X\n")])
    assert code == 0
    assert calls == []
    assert list(work.iterdir()) == []
    # Without --out the notes go to stdout.
    src = tmp_path / "prs.json"
    code, stdout, _ = _run(builder, ["--prs", str(src), "--version", "1.0.0"], capsys)
    assert code == 0 and "- X (#1, @alice)" in stdout
