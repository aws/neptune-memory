# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 code fetcher, GitHub sources.

A ``github.com/<owner>/<repo>`` root reads that repository on github.com only,
signed in with the gh CLI's stored login. The host check is unit-tested here;
the commit-unit model runs over FX-REPO-LOCAL (a local bare repo over
``file://``) with a GitHub runner, and the gh credential wiring runs through
git's own ``credential fill`` with a fake ``gh`` on PATH (no network).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(ROOT))
from _bf2 import repo_fixture  # noqa: E402
from neptune_memory.backfill import cli, fetch_proc, register  # noqa: E402
from neptune_memory.backfill import executor as EX  # noqa: E402
from neptune_memory.backfill.fetchers import code as fc  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.backfill.units import AuthExpired  # noqa: E402

#: Rows that run.
#: Lower than the tree this was ported from: no opt-in live GitHub case (it needs network and no CI
#: lane runs it) and no package-root case (this repository does not support package roots).
MIN_COLLECTED = 25

GH_ROOT = "github.com/octo-org/hello.world"
GH_REMOTE = "https://github.com/octo-org/hello.world.git"


def _need_git():
    if repo_fixture.git_available():
        return
    if os.environ.get("NM_REQUIRE_GIT") == "1":
        pytest.fail("git not available")
    pytest.skip("git not available")


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    _need_git()
    return repo_fixture.build(tmp_path_factory.mktemp("fgh"))


# ── the root and the host check ───────────────────────────────────────────

def test_github_root_grammar():
    assert fc.github_repo(GH_ROOT) == "octo-org/hello.world"
    assert fc.validate_root(GH_ROOT) == GH_ROOT
    for paste in ("https://github.com/octo-org/hello.world", GH_REMOTE,
                  "https://github.com/octo-org/hello.world/"):
        assert fc.root_from_input(paste) == GH_ROOT
    assert fc.root_from_input("hello") == "hello"
    for bad in ("github.com/-x/y", "github.com/o/r.git", "github.com/o", "github.com/o/r/x",
                "github.com/o/..", "gitlab.com/o/r", "github.com.evil.example/o/r",
                "github.com/o/r;x", "GITHUB.COM/o/r"):
        assert fc.github_repo(bad) is None, bad
        with pytest.raises(fc.ArgvRejected):
            fc.validate_root(bad)


def test_github_is_the_only_host():
    assert fc.HOST_ALLOWLIST == {"github.com"} and fc.GITHUB_HOST == "github.com"
    for ok in (GH_REMOTE, "https://github.com/octo-org/hello.world",
               "ssh://git@github.com/octo-org/hello.world.git",
               "https://github.com/Octo-Org/Hello.World.git"):
        assert fc.validate_remote(ok, GH_ROOT) == ok
    for bad in ("https://gitlab.com/octo-org/hello.world.git",
                "https://api.github.com/octo-org/hello.world.git",
                "https://github.com.evil.example/octo-org/hello.world.git",
                "https://x-access-token:t0k@github.com/octo-org/hello.world.git",
                "https://t0k@github.com/octo-org/hello.world.git",
                "ssh://bob@github.com/octo-org/hello.world.git",
                "https://github.com:8443/octo-org/hello.world.git",
                "https://github.com/octo-org/other.git",
                "https://github.com/octo-org/hello.world.git?x=1",
                "http://github.com/octo-org/hello.world.git",
                "ssh://git@gitlab.com/octo-org/hello.world.git"):
        with pytest.raises(fc.ArgvRejected):
            fc.validate_remote(bad, GH_ROOT)
    # A root that is not github.com/<owner>/<repo> takes no remote at all.
    for root in ("hello", "gitlab.com/octo-org/hello.world"):
        with pytest.raises(fc.ArgvRejected):
            fc.validate_remote(GH_REMOTE, root)
        with pytest.raises(fc.ArgvRejected):
            fc.canonical_fetch_command(root, "main", GH_REMOTE)


def test_github_command_round_trip_and_runner():
    cmd = fc.canonical_fetch_command(GH_ROOT, "main")
    assert cmd == f"neptune-memory-fetch code --branch main -- {GH_ROOT}"
    args = fc.parse_fetch_command(cmd)
    assert (args.root_id, args.branch, args.remote) == (GH_ROOT, "main", GH_REMOTE)
    f = fc.CodeFetcher.from_registration(
        {"source_key": f"code:{GH_ROOT}", "root_id": GH_ROOT, "fetch_command": cmd},
        mirror_root=Path("/nonexistent"))
    assert f.runner.github and f.runner.config_pairs == () and f.source_key == f"code:{GH_ROOT}"
    ssh = "ssh://git@github.com/octo-org/hello.world.git"
    assert fc.parse_fetch_command(fc.canonical_fetch_command(GH_ROOT, "main", ssh)).remote == ssh
    # An ssh remote on github.com is read with the GitHub runner too.
    over_ssh = fc.CodeFetcher.from_registration(
        {"source_key": f"code:{GH_ROOT}", "root_id": GH_ROOT,
         "fetch_command": fc.canonical_fetch_command(GH_ROOT, "main", ssh)},
        mirror_root=Path("/nonexistent"))
    assert over_ssh.runner.github and over_ssh.args.remote == ssh
    # Only a remote off github.com (a test's local repository) gets the plain runner.
    assert not fc.runner_for("file:///tmp/remote.git", "code:local").github


# ── a computer with no git program ──────────────────────────────────────
# Some build hosts and owners' machines have no git. Each row empties PATH,
# so git cannot be found whatever the host has.

@pytest.fixture
def no_git(tmp_path, monkeypatch):
    empty = tmp_path / "no-git-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    return empty


def test_without_git_registration_and_the_runners_still_build(no_git):
    """runner_for and from_registration take no git; the round trip works."""
    gh = fc.CodeFetcher.from_registration(
        {"source_key": f"code:{GH_ROOT}", "root_id": GH_ROOT,
         "fetch_command": fc.canonical_fetch_command(GH_ROOT, "main")},
        mirror_root=Path("/nonexistent"))
    assert gh.runner.github and gh.runner.gh is None and gh.runner.config_pairs == ()
    plain = fc.runner_for("file:///tmp/remote.git", "code:local")
    assert not plain.github and plain.config_pairs == ()


def test_without_git_a_step_that_needs_git_is_the_plain_coded_error(no_git):
    """A step that really runs git raises GitMissing: a GitError (so every
    caller that retries or reports a GitError still catches it) with a plain
    owner line naming git and what to install. The fetch script reports it as
    one person-class line, never as a retried transient error."""
    gh = fc.CodeFetcher.from_registration(
        {"source_key": f"code:{GH_ROOT}", "root_id": GH_ROOT,
         "fetch_command": fc.canonical_fetch_command(GH_ROOT, "main")},
        mirror_root=Path("/nonexistent"))
    with pytest.raises(fc.GitMissing) as exc:
        gh.branch_exists()
    assert isinstance(exc.value, fc.GitError)
    line = exc.value.owner_line
    assert line == fc.GIT_MISSING and owner_text_ok(line)
    assert "git" in line and "install" in line.lower()
    err = fetch_proc._error_line(exc.value, f"code:{GH_ROOT}")
    assert (err["class"], err["line"]) == ("person", fc.GIT_MISSING)
    assert fetch_proc._exit_for(err) == fetch_proc.EXIT_NEEDS_PERSON
    # register's GitHub check shows the same line, not "try again".
    assert register._check_github(f"code:{GH_ROOT}", GH_ROOT,
                                  fc.canonical_fetch_command(GH_ROOT, "main")) \
        == (cli.ERROR, fc.GIT_MISSING)


# ── the commit-unit model over a local remote ─────────────────────────────

def _gh_fetcher(repo, tmp_path, commit_range=None):
    args = fc.CodeArgs(root_id=GH_ROOT, branch=repo_fixture.BRANCH, remote=repo.url, argv=(),
                       commit_range=commit_range)
    return fc.CodeFetcher(args, tmp_path / "mirror.git", source_key=f"code:{GH_ROOT}",
                          runner=fc.GitRunner(allow_file=True, github=True,
                                              source_key=f"code:{GH_ROOT}"))


def test_github_source_lists_and_fetches_its_commits(repo, tmp_path):
    c = repo.commits
    f = _gh_fetcher(repo, tmp_path)
    units = f.list_units()
    assert [u.unit_id for u in units] == repo.first_parent
    assert all(u.key == f"code:{GH_ROOT}:{u.unit_id}" for u in units)
    assert [u.unit_id for u in f.list_units(wm=c["c04"])] == \
        [c[f"c{k:02d}"] for k in range(5, 13)]
    unit = f.fetch_unit(units[-1])
    assert unit.complete and unit.title.startswith(f"{GH_ROOT}: ")
    assert unit.canonical_url == \
        f"https://github.com/octo-org/hello.world/commit/{units[-1].unit_id}"
    assert f.newest_change() == units[-1].unit_id
    assert fc.CodeFetcher.next_watermark(units[:3]) == units[2].unit_id
    assert f.branch_exists() and f.resolve(c["c05"][:9]) == c["c05"]
    r = _gh_fetcher(repo, tmp_path / "r", commit_range=(c["c03"], c["c08"]))
    assert [u.unit_id for u in r.list_units()] == [c[f"c{k:02d}"] for k in range(4, 9)]


# ── the gh sign-in ────────────────────────────────────────────────────────

def _fake_gh(tmp_path, body):
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    gh = d / "gh"
    gh.write_text("#!/bin/sh\n" + body)
    gh.chmod(0o755)
    return d


def _fill(runner):
    query = "protocol=https\nhost=github.com\npath=octo-org/hello.world.git\n\n"
    return subprocess.run(runner.argv(["credential", "fill"]), env=runner.env(), text=True,
                          capture_output=True, cwd="/", input=query)


def test_gh_login_is_the_only_credential_and_no_token_passes(tmp_path, monkeypatch):
    _need_git()
    # The fake gh answers with whether a token variable reached it.
    bin_dir = _fake_gh(tmp_path, 'echo username=x-access-token\necho '
                                 '"password=from-gh-${GH_TOKEN:-none}-${GITHUB_TOKEN:-none}"\n')
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("GH_TOKEN", "leak1")
    monkeypatch.setenv("GITHUB_TOKEN", "leak2")
    # A host helper that would answer is cleared for github.com.
    runner = fc.GitRunner(github=True, source_key=f"code:{GH_ROOT}",
                          config_pairs=[("credential.helper", "!f() { echo password=host; }; f")])
    assert runner.gh == str(bin_dir / "gh")
    assert not set(fc.TOKEN_ENV) & set(runner.env())
    proc = _fill(runner)
    assert proc.returncode == 0, proc.stderr
    assert "password=from-gh-none-none" in proc.stdout
    # A runner for another host has no gh helper in its argv.
    assert not any("git-credential" in a for a in fc.GitRunner().argv(["fetch"]))


def test_no_gh_login_fails_closed_as_a_github_sign_in(tmp_path, monkeypatch):
    _need_git()
    bin_dir = _fake_gh(tmp_path, "exit 1\n")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    runner = fc.GitRunner(github=True, source_key=f"code:{GH_ROOT}")
    proc = _fill(runner)
    assert proc.returncode != 0
    with pytest.raises(AuthExpired) as e:
        runner._raise(proc.stderr)
    assert e.value.credential == "github" and e.value.source_key == f"code:{GH_ROOT}"
    # No gh on PATH at all: no helper, the same refusal.
    monkeypatch.setenv("PATH", "/nonexistent")
    bare = fc.GitRunner(github=True)
    assert bare.gh is None and not any("git-credential" in a for a in bare.argv(["fetch"]))
    for err in ("remote: Repository not found.\nfatal: repository "
                "'https://github.com/octo-org/hello.world.git/' not found",):
        with pytest.raises(fc.GitHubNotFound):
            runner._raise(err)
        with pytest.raises(fc.GitError):
            fc.GitRunner()._raise(err)
    with pytest.raises(AuthExpired) as e:
        fc.GitRunner(source_key="code:local")._raise("fatal: Authentication failed for 'x'")
    assert e.value.credential == "git-https"


def test_tokens_never_reach_the_fetch_child_and_lines_are_plain():
    env = fetch_proc.child_env({"PATH": "/bin", "HOME": "/h", "GH_TOKEN": "t",
                                "GITHUB_TOKEN": "t", "SSH_AUTH_SOCK": "/s"})
    assert not set(fc.TOKEN_ENV) & set(env) and env["SSH_AUTH_SOCK"] == "/s"
    assert owner_text_ok(EX.SIGN_IN["github"])
    assert "gh auth login" in EX.SIGN_IN["github"]


# ── the register check (one ls-remote) ─────────────────────────────────────

class _LsRemote:
    """A runner whose bounded ``call`` answers one ls-remote (or raises)."""

    def __init__(self, out="", exc=None):
        self.out, self.exc, self.calls = out, exc, []

    def call(self, args, timeout=None):
        assert timeout == fc.ANCESTRY_TIMEOUT_S
        self.calls.append(list(args))
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(args, 0, self.out, "")


def test_github_register_check_lines():
    key, root = "code:github.com/o/r", "github.com/o/r"
    cmd = fc.canonical_fetch_command(root, "main")
    ok = _LsRemote(out=f"{'a' * 40}\trefs/heads/main\n")
    assert register._check_github(key, root, cmd, runner=ok) is None
    assert ok.calls == [["ls-remote", "--heads", "--end-of-options",
                         "https://github.com/o/r.git", "refs/heads/main"]]
    rg = register
    cases = ((_LsRemote(out=""), (cli.ERROR, rg.GITHUB_NO_BRANCH)),
             (_LsRemote(exc=fc.GitHubNotFound(key)), (cli.ERROR, rg.GITHUB_NOT_FOUND)),
             (_LsRemote(exc=AuthExpired("github", key)), (cli.PAUSED_SIGNIN, rg.GITHUB_SIGNIN)),
             (_LsRemote(exc=fc.GitError("timeout")), (cli.ERROR, rg.ROOT_NOT_CHECKED)))
    for runner, want in cases:
        assert rg._check_github(key, root, cmd, runner=runner) == want
    for line in (rg.GITHUB_NO_BRANCH, rg.GITHUB_NOT_FOUND, rg.GITHUB_SIGNIN, rg.BAD_CODE):
        assert owner_text_ok(line), line


def test_register_resolves_the_github_default_branch():
    """One ``ls-remote --symref`` of HEAD names the repository's
    default branch; each failure is the GitHub check's own line."""
    key, root = "code:github.com/octocat/Hello-World", "github.com/octocat/Hello-World"
    head = f"ref: refs/heads/master\tHEAD\n{'a' * 40}\tHEAD\n"
    ok = _LsRemote(out=head)
    assert register.default_branch(root, runner=ok) == ("master", None)
    assert ok.calls == [["ls-remote", "--symref", "--end-of-options",
                         "https://github.com/octocat/Hello-World.git", "HEAD"]]
    rg = register
    # An ssh-only reader's --remote is the remote it is read through.
    ssh = _LsRemote(out=head)
    assert register.default_branch(root, "ssh://git@github.com/octocat/Hello-World.git",
                                   runner=ssh) == ("master", None)
    assert ssh.calls[0][-2] == "ssh://git@github.com/octocat/Hello-World.git"
    # No branch named (an empty repository), or one register cannot use:
    # only --branch gets past it, so the line names --branch, not a retry.
    cases = ((_LsRemote(out=""), (cli.ERROR, rg.GITHUB_NO_DEFAULT)),
             (_LsRemote(out=f"{'a' * 40}\tHEAD\n"), (cli.ERROR, rg.GITHUB_NO_DEFAULT)),
             (_LsRemote(out="ref: refs/heads/-x\tHEAD\n"), (cli.ERROR, rg.GITHUB_NO_DEFAULT)),
             (_LsRemote(exc=fc.GitHubNotFound(key)), (cli.ERROR, rg.GITHUB_NOT_FOUND)),
             (_LsRemote(exc=AuthExpired("github", key)), (cli.PAUSED_SIGNIN, rg.GITHUB_SIGNIN)),
             (_LsRemote(exc=fc.GitError("timeout")), (cli.ERROR, rg.ROOT_NOT_CHECKED)))
    for runner, want in cases:
        assert rg.default_branch(root, runner=runner) == (None, want), runner.out
    assert owner_text_ok(rg.GITHUB_NO_BRANCH) and owner_text_ok(rg.GITHUB_NO_DEFAULT)
    assert "main is assumed" not in rg.GITHUB_NO_BRANCH


# ── cross-source links: a commit's pull requests ─────────────────────────

_HEAD = "commit " + "ab" * 20 + "\nAuthor: a (#99) <a@example.com>\nDate:   d\n\n"


@pytest.mark.parametrize("message,want", [
    ("    Use X (#12)\n", [12]),                                     # squash merge subject
    ("    Merge pull request #7 from octo/branch\n", [7]),            # merge commit subject
    # Only the subject's last (#N): the body and earlier subject numbers are
    # not read (they can be a ported change's number).
    ("    Use X (#12) (#13)\n    \n    Follows (#4); again (#12)\n", [13]),
    ("    \n    Use X (#12)  \n", [12]),                             # first non-empty line
])
def test_pull_links_from_the_message(message, want):
    text = _HEAD + message + "\ndiff --git a/f b/f\n+(#555)\n"
    assert fc.pull_links(text, "octo-org/hello.world") == [
        f"https://github.com/octo-org/hello.world/pull/{n}" for n in want]


@pytest.mark.parametrize("message", [
    "    see octo/other#12 and https://github.com/x/y/pull/3\n",  # another repository's form
    "    issue #12 without parentheses\n",
    "    (#0) (#012)\n",
    "    Merge branch 'pull request #7'\n",
    "    Use X (#12) for now\n",                                    # not at the subject's end
    # A cherry-picked upstream subject kept in the body (valkey ports redis).
    "    Port a fix from redis\n    \n    Port redis/redis change (#99)\n",
    "    Port a fix\n    \n    Merge pull request #7 from octo/branch\n",
])
def test_pull_links_ignore_other_refs(message):
    assert fc.pull_links(_HEAD + message, "octo-org/hello.world") == []


def test_pull_links_read_neither_header_nor_diff_and_need_github():
    text = _HEAD + "    Use X\n\ndiff --git a/f b/f\n+    Use Y (#5)\n"
    assert fc.pull_links(text, "octo-org/hello.world") == []  # author "(#99)", diff "(#5)"
    assert fc.pull_links(_HEAD + "    Use X (#5)\n", None) == []
    assert fc.commit_links(_HEAD + "    Use X (#5)\n", "local-repo") == []


def test_pull_links_read_one_subject_however_many_body_lines_name():
    """At most one pull request per commit: a body listing many (a release
    commit's changelog) links none of them."""
    msg = "    Release 8.1 (#40)\n    \n" + "".join(f"    item (#{n})\n" for n in range(1, 25))
    assert fc.pull_links(_HEAD + msg, "octo-org/hello.world") == [
        "https://github.com/octo-org/hello.world/pull/40"]


def test_github_commit_unit_links_what_commit_links_finds(repo, tmp_path):
    f = _gh_fetcher(repo, tmp_path)
    for ref in f.list_units():
        unit = f.fetch_unit(ref)
        assert unit.linked_urls == (fc.commit_links(unit.body, GH_ROOT) or None)
