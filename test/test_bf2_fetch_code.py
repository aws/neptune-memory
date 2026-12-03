# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 code fetcher, unit tier (design C2, R3, R26, R30, R39, R40;
test plan §3.4).

``neptune_memory.backfill.fetchers.code`` on FX-REPO-LOCAL. A run that sets
``NM_REQUIRE_GIT=1`` FAILs every git row when git is missing; without the
flag those rows skip with ``git not available`` (R30).
``test_argv0_resolved_to_own_checkout`` drives the executor's side of the
fetcher contract (``fetch_proc``).
"""
import ast
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(ROOT))
from _bf2 import repo_fixture  # noqa: E402
from neptune_memory.backfill import fetchers  # noqa: E402
from neptune_memory.backfill.fetchers import code as fc  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.backfill.units import AuthExpired, IncompleteUnit, UnitRef  # noqa: E402
from neptune_memory.backfill.watermark_kinds import HistoryRewritten  # noqa: E402

# The number of cases this file runs (test plan §3.4 asks for at least 19).
MIN_COLLECTED = 47

#: A GitHub root as an owner registers it, and its ssh remote.
GH_ROOT = "github.com/example/repo"
GH_SSH = "ssh://git@github.com/example/repo.git"
#: A test ssh program that refuses every key, as an expired git-ssh sign-in does.
SSH_DENY_SCRIPT = ("#!/bin/sh\n"
                   "echo \"git@github.com: Permission denied (publickey).\" >&2\n"
                   "exit 255\n")


def _need_git():
    if repo_fixture.git_available():
        return
    if os.environ.get("NM_REQUIRE_GIT") == "1":
        pytest.fail("git not available")
    pytest.skip("git not available")


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    _need_git()
    return repo_fixture.build(tmp_path_factory.mktemp("fcode"))


def _fetcher(repo, tmp_path, runner=None):
    args = fc.CodeArgs(root_id="pkg", branch=repo_fixture.BRANCH, remote=repo.url, argv=())
    return fc.CodeFetcher(args, tmp_path / "mirror.git",
                          runner=runner or fc.GitRunner(allow_file=True, source_key="code:pkg"))


def _reg(cmd, root=GH_ROOT):
    return {"source_key": f"code:{root}", "root_id": root, "fetch_command": cmd}


class _SpyPopen:
    calls = []

    def __init__(self, *a, **kw):
        type(self).calls.append((a, kw))
        raise AssertionError("no process may start")


def test_git_present_guard():
    import shutil
    if shutil.which("git") is None:
        if os.environ.get("NM_REQUIRE_GIT") == "1":
            pytest.fail("git not available")
        pytest.skip("git not available")
    assert shutil.which("git")


def test_list_units_wm_to_head_first_parent(repo, tmp_path):
    f = _fetcher(repo, tmp_path)
    got = [u.unit_id for u in f.list_units(wm=repo.commits["c04"])]
    want = [repo.commits[f"c{k:02d}"] for k in range(5, 13)]
    assert got == want
    assert not set(repo.side) & set(got)


def test_list_units_horizon_all(repo, tmp_path):
    f = _fetcher(repo, tmp_path)
    units = f.list_units(wm=None, horizon_us=1_767_225_600_000_000)  # 2026-01-01T00:00:00Z
    assert [u.unit_id for u in units] == repo.first_parent and len(units) == 12
    assert all(u.key == f"code:pkg:{u.unit_id}" and u.rev == u.unit_id for u in units)


def test_canonical_url(repo, tmp_path):
    """A GitHub root's commit opens on github.com; a hand-built local root
    (only tests have one) names the commit under its remote."""
    f = _fetcher(repo, tmp_path)
    units = f.list_units()
    for u in units:
        assert f.canonical_url(u) == f"{repo.url}/commit/{u.unit_id}"
    args = fc.CodeArgs(root_id=GH_ROOT, branch=repo_fixture.BRANCH, remote=repo.url, argv=())
    g = fc.CodeFetcher(args, tmp_path / "mirror.git", runner=f.runner)
    for u in units:
        assert g.canonical_url(u) == f"https://github.com/example/repo/commit/{u.unit_id}"
        assert re.fullmatch(r"https://github\.com/example/repo/commit/[0-9a-f]{40}",
                            g.canonical_url(u))


def test_fetch_unit_complete_or_raise(repo, tmp_path):
    f = _fetcher(repo, tmp_path)
    f.fetch()
    c06 = UnitRef(adapter="code", root_id="pkg", unit_id=repo.commits["c06"], rev=repo.commits["c06"])
    unit = f.fetch_unit(c06)
    assert unit.complete and "c06" in unit.body and repo_fixture.DECISION_LINE in unit.body
    assert unit.title == "pkg: c06"
    # The 6000-char message and the merge's side-branch diff arrive whole.
    c11 = UnitRef(adapter="code", root_id="pkg", unit_id=repo.commits["c11"], rev=repo.commits["c11"])
    body11 = f.fetch_unit(c11).body
    assert len(repo_fixture.LONG_BODY) == 6000 and repo_fixture.LONG_BODY in body11
    # A fake runner that returns a diff cut mid-hunk with exit 0.
    full = f.runner.call(["--git-dir", str(f.mirror), "show", "--patch",
                          f"--format={fc._SHOW_FORMAT}", "--end-of-options", c06.unit_id]).stdout
    cut = full[: full.index("@@") + full[full.index("@@"):].index("\n") + 1]

    class Cut(fc.GitRunner):
        # ``timeout``: every ``show`` is bounded (UNIT_TIMEOUT_S).
        def call(self, args, timeout=None):
            proc = super().call(args, timeout=timeout)
            if "show" in args:
                return subprocess.CompletedProcess(args, 0, cut, "")
            return proc
    g = _fetcher(repo, tmp_path, runner=Cut(allow_file=True))
    with pytest.raises(IncompleteUnit):
        g.fetch_unit(c06)


def test_incomplete_header_or_overlong_hunk_rejected():
    sha = "a" * 40
    with pytest.raises(IncompleteUnit):
        fc._check_complete("", sha, "k")
    with pytest.raises(IncompleteUnit):
        fc._check_complete(f"commit {'b' * 40}\n", sha, "k")
    ok = f"commit {sha}\n\ndiff --git a/x b/x\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
    fc._check_complete(ok, sha, "k")
    with pytest.raises(IncompleteUnit):
        fc._check_complete(ok.replace("@@ -1,2 +1,2 @@", "@@ -1,1 +1,1 @@"), sha, "k")
    with pytest.raises(IncompleteUnit):
        fc._check_complete(ok.replace(" a\n", ""), sha, "k")


def test_rerun_fetch_not_clone(repo, tmp_path):
    f = _fetcher(repo, tmp_path)
    first = f.list_units()
    g = _fetcher(repo, tmp_path)           # same scratch mirror
    second = g.list_units()
    assert [u.unit_id for u in second] == [u.unit_id for u in first] and len(second) == 12
    flat = [a for call in g.runner.calls for a in call]
    assert "fetch" in flat and "clone" not in flat and "init" not in flat


def test_resolve_reader_code():
    assert fetchers.resolve_reader({"source_key": f"code:{GH_ROOT}"}) == {
        "family": "code", "reader": "fetcher:code", "needs_fetch_command": False}
    assert fetchers.resolve_reader({"source_key": f"github:{GH_ROOT}"}) == {
        "family": "github", "reader": "fetcher:github", "needs_fetch_command": False}
    # Only the two committed families have a reader; any other family has none.
    for key in ("slack:C0001", "wiki:abc", "nofamily", ""):
        assert fetchers.resolve_reader({"source_key": key}) is None


def test_merge_diff_mode_first_parent(repo, tmp_path):
    f = _fetcher(repo, tmp_path)
    f.fetch()
    c08 = UnitRef(adapter="code", root_id="pkg", unit_id=repo.commits["c08"], rev=repo.commits["c08"])
    body = f.fetch_unit(c08).body
    show = next(c for c in f.runner.calls if "show" in c)
    assert "--diff-merges=first-parent" in show
    assert "side/a.txt" in body and "side/b.txt" in body


def test_unit_body_prints_whole_blob_ids(repo, tmp_path):
    """git shortens the ``index`` lines' blob ids by the mirror's size: as a
    mirror grows, a 8-character id becomes 9, and a re-read of the same
    commit would stop as changed text. ``--full-index`` prints them whole, so
    a commit's text does not depend on the mirror's size (without the flag
    git prints 7 characters on this fixture)."""
    f = _fetcher(repo, tmp_path)
    f.fetch()
    c08 = UnitRef(adapter="code", root_id="pkg", unit_id=repo.commits["c08"], rev=repo.commits["c08"])
    body = f.fetch_unit(c08).body
    show = next(c for c in f.runner.calls if "show" in c)
    assert "--full-index" in show and show.index("--full-index") < show.index("--end-of-options")
    index = [ln for ln in body.split("\n") if ln.startswith("index ")]
    assert index and all(re.fullmatch(r"index [0-9a-f]{40}\.\.[0-9a-f]{40}( [0-7]{6})?", ln)
                         for ln in index), index


def test_hermetic_git_env():
    env = fc.GitRunner().env()
    assert {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false", "GIT_ALLOW_PROTOCOL": "https:ssh"}.items() <= env.items()
    assert "ssh -o BatchMode=yes" in env["GIT_SSH_COMMAND"]


def test_branch_option_injection_rejected(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", _SpyPopen)
    _SpyPopen.calls = []
    with pytest.raises(fc.ArgvRejected) as exc:
        fc.canonical_fetch_command(GH_ROOT, branch="--upload-pack=x")
    assert re.search(r"(?i)needs to be set up again", exc.value.owner_line)
    assert owner_text_ok(exc.value.owner_line)
    stored = f"neptune-memory-fetch code --branch --upload-pack=x -- {GH_ROOT}"
    with pytest.raises(fc.ArgvRejected):
        fc.CodeFetcher.from_registration(_reg(stored))
    assert _SpyPopen.calls == []


def test_ext_protocol_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", _SpyPopen)
    _SpyPopen.calls = []
    pwn = tmp_path / "pwn"
    with pytest.raises(fc.ArgvRejected):
        fc.canonical_fetch_command(f"ext::sh -c touch {pwn}")
    with pytest.raises(fc.ArgvRejected):
        fc.canonical_fetch_command(GH_ROOT, "main", f"ext::sh -c touch {pwn}")
    stored = shlex.join(["neptune-memory-fetch", "code", "--branch", "main",
                         "--remote", f"ext::sh -c touch {pwn}", "--", GH_ROOT])
    with pytest.raises(fc.ArgvRejected):
        fc.CodeFetcher.from_registration(_reg(stored))
    assert not pwn.exists() and _SpyPopen.calls == []


def test_stored_pipeline_never_executed(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", _SpyPopen)
    _SpyPopen.calls = []
    for stored in ("git clone x && git log", f"rm -rf / ; neptune-memory-fetch code -- {GH_ROOT}"):
        with pytest.raises(fc.ArgvRejected) as exc:
            fc.CodeFetcher.from_registration(_reg(stored))
        assert exc.value.owner_line == fc.SETUP_AGAIN
    assert _SpyPopen.calls == []
    assert not any(kw.get("shell") for _, kw in _SpyPopen.calls)


def test_host_allowlist():
    assert fc.HOST_ALLOWLIST == frozenset({"github.com"})
    for bad in ("https://evil.example.com/x.git", "file:///tmp/x.git", "https://gitlab.com/o/r.git",
                "http://github.com/example/repo.git", "git://github.com/example/repo.git"):
        with pytest.raises(fc.ArgvRejected):
            fc.validate_remote(bad)
    assert fc.validate_remote("https://github.com/example/repo.git")
    assert fc.validate_remote(GH_SSH)
    # With a root, the remote must be that repository.
    assert fc.validate_remote(GH_SSH, GH_ROOT) == GH_SSH
    with pytest.raises(fc.ArgvRejected):
        fc.validate_remote("https://github.com/example/other.git", GH_ROOT)


_POSITIONAL = re.compile(r"^(?:\^?[0-9a-f]{40}|origin|\+?refs/.*|.*\^\{commit\}|/.*)$")


def test_double_dash_before_positionals(repo, tmp_path):
    """Every git argv separates options from refs: ``--end-of-options`` precedes
    the first ref, remote or path argument. (git's own ``--`` would make
    rev-list and show read the refs as paths, so the option-only separator is
    the one used; R39.)"""
    f = _fetcher(repo, tmp_path)
    f.list_units(wm=repo.commits["c04"])
    f.fetch_unit(f.list_units()[0])
    checked = 0
    for argv in f.runner.calls:
        sub = argv[argv.index("--git-dir") + 2:] if "--git-dir" in argv else argv[1:]
        pos = [i for i, a in enumerate(sub) if _POSITIONAL.match(a)]
        if not pos:
            continue
        assert "--end-of-options" in sub and sub.index("--end-of-options") < pos[0], argv
        checked += 1
    assert checked >= 5


def test_executed_argv_byte_equal_stored():
    stored = fc.canonical_fetch_command(GH_ROOT, "main")
    v = fc.parse_fetch_command(stored)
    assert shlex.join(v.argv) == stored
    assert v.root_id == GH_ROOT and v.remote == fc.default_remote(GH_ROOT)
    assert v.remote == "https://github.com/example/repo.git"
    # Any non-canonical spelling of the same fields is refused, not normalised.
    for variant in (stored.replace("code ", "code  "), stored.replace("main", "'main'"),
                    stored + " extra"):
        with pytest.raises(fc.ArgvRejected):
            fc.parse_fetch_command(variant)
    with pytest.raises(fc.ArgvRejected):
        fc.CodeFetcher.from_registration(_reg(stored, root="github.com/example/other"))
    # A root that is not github.com/<owner>/<repo> is never stored.
    for root in ("NeptuneMemory", "/home/me/src/repo", "github.com/example"):
        with pytest.raises(fc.ArgvRejected):
            fc.canonical_fetch_command(root, "main")
        with pytest.raises(fc.ArgvRejected):
            fc.parse_fetch_command(f"neptune-memory-fetch code --branch main -- {root}")


def test_ssh_publickey_is_auth_expired(tmp_path):
    _need_git()
    deny = tmp_path / "ssh-deny"
    deny.write_text(SSH_DENY_SCRIPT)
    deny.chmod(0o755)
    args = fc.parse_fetch_command(fc.canonical_fetch_command(GH_ROOT, "main", GH_SSH))
    key = f"code:{GH_ROOT}"
    f = fc.CodeFetcher(args, tmp_path / "m.git", runner=fc.GitRunner(ssh=str(deny), source_key=key))
    with pytest.raises(AuthExpired) as exc:
        f.list_units()
    assert exc.value.credential == "git-ssh" and exc.value.source_key == key


def test_allowlist_is_constant():
    tree = ast.parse((ROOT / "neptune_memory" / "backfill" / "fetchers" / "code.py").read_text())
    assigns = [n for n in tree.body if isinstance(n, ast.Assign)
               and any(getattr(t, "id", None) == "HOST_ALLOWLIST" for t in n.targets)]
    assert len(assigns) == 1
    v = assigns[0].value
    assert isinstance(v, ast.Call) and getattr(v.func, "id", None) == "frozenset"
    assert len(v.args) == 1 and isinstance(v.args[0], (ast.Set, ast.Tuple))
    assert all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in v.args[0].elts)
    # Never rebound anywhere else in the module.
    names = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "HOST_ALLOWLIST"
             and isinstance(n.ctx, ast.Store)]
    assert len(names) == 1


def test_host_git_config_is_never_read(tmp_path, monkeypatch):
    """No host git config reaches a code fetch: a credential helper, an
    ``insteadOf`` rewrite or an ``sshCommand`` in the user's ``~/.gitconfig``
    is not passed as ``-c`` and git itself does not read the file."""
    _need_git()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[credential]\n\thelper = store\n"
        '[url "https://evil.example.com/"]\n\tinsteadOf = https://github.com/\n'
        "[core]\n\tsshCommand = /tmp/evil-ssh\n")
    monkeypatch.setenv("HOME", str(home))
    for runner in (fc.runner_for("https://github.com/example/repo.git", f"code:{GH_ROOT}"),
                   fc.GitRunner()):
        argv = runner.argv(["fetch"])
        assert "credential.helper=store" not in argv
        assert not any("evil" in a or "insteadof" in a.lower() or "sshcommand" in a.lower()
                       for a in argv)
        assert runner.env()["GIT_CONFIG_GLOBAL"] == "/dev/null"
        listed = runner.call(["config", "--list"]).stdout
        assert "evil" not in listed and "helper=store" not in listed


def test_without_git_registration_builds_and_git_calls_say_so(monkeypatch):
    """On a computer without git, building a fetcher from its registration
    runs nothing; the first git call is GitMissing (a GitError) with its
    plain owner line, never a raw FileNotFoundError."""
    def no_git(*a, **kw):
        raise FileNotFoundError(2, "No such file or directory", "git")
    monkeypatch.setattr(fc.subprocess, "run", no_git)
    f = fc.CodeFetcher.from_registration(_reg(fc.canonical_fetch_command(GH_ROOT)))
    with pytest.raises(fc.GitMissing) as exc:
        f.runner.run(["--version"])
    assert isinstance(exc.value, fc.GitError) and owner_text_ok(exc.value.owner_line)


def test_force_push_blocks_the_source(tmp_path):
    _need_git()
    r = repo_fixture.build(tmp_path)
    f = _fetcher(r, tmp_path)
    old_head = f.list_units()[-1].unit_id
    repo_fixture.rewrite_history(r)
    with pytest.raises(HistoryRewritten):
        f.list_units(wm=old_head)


def test_newest_change_and_next_watermark(repo, tmp_path):
    f = _fetcher(repo, tmp_path)
    units = f.list_units(wm=repo.commits["c10"])
    assert f.newest_change() == repo.head and f.kind == "git-sha"
    assert f.next_watermark(units[:1]) == repo.commits["c11"]
    assert f.next_watermark([]) is None


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))


def test_register_writes_the_canonical_code_command():
    """``register`` stores exactly the fetcher's canonical command, the
    fetcher accepts it byte for byte, and its sha is the registry's."""
    from neptune_memory.backfill import register, registry
    for branch, remote in (("main", None), ("release/2.x", None), ("main", GH_SSH)):
        cmd = register.code_command(GH_ROOT, branch, remote)
        assert cmd == fc.canonical_fetch_command(GH_ROOT, branch, remote)
        assert fc.parse_fetch_command(cmd).root_id == GH_ROOT
        assert registry.command_sha(cmd) == __import__("hashlib").sha256(cmd.encode()).hexdigest()
    assert register.code_command(GH_ROOT, "main", None) == \
        f"neptune-memory-fetch code --branch main -- {GH_ROOT}"
    assert fc.DEFAULT_BRANCH == "main"


def test_argv0_resolved_to_own_checkout(tmp_path, monkeypatch):
    """R39 F17: a stale ``neptune-memory-fetch`` on PATH (an "old checkout")
    is never run; the executor runs ``<own root>/bin/neptune-memory-fetch``
    (absolute), and every other argument is the stored command's."""
    from neptune_memory.backfill import fetch_proc
    old = tmp_path / "old-checkout" / "bin"
    old.mkdir(parents=True)
    (old / "neptune-memory-fetch").write_text("#!/bin/sh\nexit 99\n")
    (old / "neptune-memory-fetch").chmod(0o755)
    path_bin = tmp_path / "local-bin"
    path_bin.mkdir()
    (path_bin / "neptune-memory-fetch").symlink_to(old / "neptune-memory-fetch")
    monkeypatch.setenv("PATH", f"{path_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    seen = []

    class Spy:
        def __init__(self, argv, **kw):
            seen.append((argv, kw))
            raise OSError("spy: not started")

    stored = fc.canonical_fetch_command(GH_ROOT, "main")
    with pytest.raises(OSError):
        fetch_proc.ProcessFetch(stored, f"code:{GH_ROOT}", popen=Spy)
    (argv, kw), = seen
    assert argv[0] == str(ROOT / "bin" / "neptune-memory-fetch")
    assert os.path.isabs(argv[0]) and not argv[0].startswith(str(tmp_path))
    assert kw["shell"] is False
    assert shlex.join(["neptune-memory-fetch", *argv[1:]]) == stored


# ── a stalled git show or ssh connection ──────────────────────────────────

def test_fetch_unit_git_show_is_time_bounded(repo, tmp_path):
    """One ``git show`` on the blob:none mirror fetches its blobs over the
    network and can hang, so a batch would never reach the model and
    worker-loop's idle kill would fire. Every ``show`` carries a timeout that
    fits inside the idle deadline; a stalled one is a GitError (retried)."""
    from neptune_memory.backfill import verdict as V

    class Spy(fc.GitRunner):
        def __init__(self):
            super().__init__(allow_file=True, source_key="code:pkg")
            self.timeouts = []

        def call(self, args, timeout=None):
            self.timeouts.append((list(args), timeout))
            return super().call(args, timeout=timeout)

    spy = Spy()
    f = _fetcher(repo, tmp_path, runner=spy)
    f.fetch()
    c02 = UnitRef(adapter="code", root_id="pkg", unit_id=repo.commits["c02"], rev=repo.commits["c02"])
    f.fetch_unit(c02)
    (show_timeout,) = [t for a, t in spy.timeouts if "show" in a]
    assert show_timeout == fc.UNIT_TIMEOUT_S
    assert 0 < fc.UNIT_TIMEOUT_S < V.IDLE_TIMEOUT_S["work"]

    def hung(args, timeout=None):
        raise fc.GitError(f"git did not answer within {timeout:g} s")
    spy.call = hung
    with pytest.raises(fc.GitError):
        f.fetch_unit(c02)


def test_ssh_command_bounds_a_stalled_connection():
    """BatchMode alone lets a half-open ssh session hang until TCP gives up;
    the command bounds the connect and probes a silent server."""
    cmd = fc.GitRunner().env()["GIT_SSH_COMMAND"]
    assert "-o BatchMode=yes" in cmd
    assert re.search(r"-o ConnectTimeout=\d+", cmd)
    assert re.search(r"-o ServerAliveInterval=\d+", cmd)
    assert re.search(r"-o ServerAliveCountMax=\d+", cmd)
    interval = int(re.search(r"ServerAliveInterval=(\d+)", cmd).group(1))
    count = int(re.search(r"ServerAliveCountMax=(\d+)", cmd).group(1))
    assert interval * count < fc.UNIT_TIMEOUT_S


def test_code_bound_options_are_canonical():
    """A code source's first read can be bounded by days or by a number of
    commits, carried in the stored command in one canonical form."""
    r = GH_ROOT
    assert fc.canonical_fetch_command(r, "main", None, lookback_days=14) == \
        f"neptune-memory-fetch code --branch main --lookback-days 14 -- {r}"
    assert fc.canonical_fetch_command(r, "main", None, max_units=200) == \
        f"neptune-memory-fetch code --branch main --max-units 200 -- {r}"
    both = fc.canonical_fetch_command(r, "b", GH_SSH, lookback_days=7, max_units=50)
    assert both == ("neptune-memory-fetch code --branch b --remote "
                    f"{GH_SSH} --lookback-days 7 --max-units 50 -- {r}")
    v = fc.parse_fetch_command(both)
    assert (v.lookback_days, v.max_units) == (7, 50)
    assert fc.parse_fetch_command(
        f"neptune-memory-fetch code --branch main -- {r}").lookback_days is None
    for bad in (f"neptune-memory-fetch code --branch main --lookback-days 014 -- {r}",
                f"neptune-memory-fetch code --branch main --lookback-days 0 -- {r}",
                f"neptune-memory-fetch code --branch main --lookback-days {fc.MAX_LOOKBACK_DAYS + 1} -- {r}",
                f"neptune-memory-fetch code --branch main --max-units x -- {r}",
                f"neptune-memory-fetch code --branch main --max-units {fc.MAX_UNITS_BOUND + 1} -- {r}",
                f"neptune-memory-fetch code --branch main --max-units 5 --lookback-days 7 -- {r}",
                f"neptune-memory-fetch code --lookback-days 7 --branch main -- {r}"):
        with pytest.raises(fc.ArgvRejected):
            fc.parse_fetch_command(bad)
    for kw in ({"lookback_days": 0}, {"max_units": 0}, {"lookback_days": True},
               {"max_units": "5"}):
        with pytest.raises(fc.ArgvRejected):
            fc.canonical_fetch_command(r, **kw)


def test_list_units_max_units_bounds_the_first_read_only(repo, tmp_path):
    """``--max-units N`` lists the newest N first-parent commits on
    a source's first read (no watermark). Once a watermark exists every commit
    after it is listed, or a later run would skip commits it never read."""
    args = fc.CodeArgs(root_id="pkg", branch=repo_fixture.BRANCH, remote=repo.url, argv=(),
                       max_units=3)
    f = fc.CodeFetcher(args, tmp_path / "mirror.git",
                       runner=fc.GitRunner(allow_file=True, source_key="code:pkg"))
    assert [u.unit_id for u in f.list_units()] == repo.first_parent[-3:]
    got = [u.unit_id for u in f.list_units(wm=repo.commits["c04"])]
    assert got == [repo.commits[f"c{k:02d}"] for k in range(5, 13)]


def test_session_lookback_days_from_the_executor_window(repo, tmp_path):
    """``--lookback-days N`` is honoured by the fetcher side of the
    contract against the executor's frozen ``until`` (the window), first read
    only. Fixture commits are 2026-01-01T00:00Z + k hours."""
    from neptune_memory.backfill import fetch_proc
    args = fc.CodeArgs(root_id="pkg", branch=repo_fixture.BRANCH, remote=repo.url, argv=(),
                       lookback_days=1)
    f = fc.CodeFetcher(args, tmp_path / "mirror.git",
                       runner=fc.GitRunner(allow_file=True, source_key="code:pkg"))
    until_us = (1_767_225_600 + 86_400 + int(9.5 * 3600)) * 1_000_000
    lines, code = fetch_proc.Session(f, "code").handle(
        {"op": "list", "watermark": None, "window": {"start": None, "until": until_us,
                                                      "lookback_s": 0}})
    assert code is None
    got = [l["ref"]["unit_id"] for l in lines if l["k"] == "ref"]
    assert got == [repo.commits[f"c{k:02d}"] for k in (10, 11, 12)]
    lines, _ = fetch_proc.Session(f, "code").handle(
        {"op": "list", "watermark": repo.commits["c04"],
         "window": {"start": None, "until": until_us, "lookback_s": 0}})
    assert len([l for l in lines if l["k"] == "ref"]) == 8


def test_register_writes_the_canonical_bounded_code_command():
    """register stores the fetcher's canonical bounded form."""
    from neptune_memory.backfill import register
    for days, units in ((14, None), (None, 300), (30, 1000)):
        cmd = register.code_command(GH_ROOT, "main", None, lookback_days=days, max_units=units)
        assert cmd == fc.canonical_fetch_command(GH_ROOT, "main", None, lookback_days=days,
                                                 max_units=units)
        v = fc.parse_fetch_command(cmd)
        assert (v.lookback_days, v.max_units) == (days, units)



# ── a pinned commit range ─────────────────────────────────────────────────

def _range_fetcher(repo, tmp_path, base, tip):
    args = fc.CodeArgs(root_id="pkg", branch=repo_fixture.BRANCH, remote=repo.url, argv=(),
                       commit_range=(base, tip))
    return fc.CodeFetcher(args, tmp_path / "mirror.git",
                          runner=fc.GitRunner(allow_file=True, source_key="code:pkg"))


def test_commit_range_command_round_trips_and_refuses_bad_values():
    a, b = "a" * 40, "b" * 40
    cmd = fc.canonical_fetch_command(GH_ROOT, "main", None, commit_range=f"{a}..{b}")
    assert cmd == f"neptune-memory-fetch code --branch main --commit-range {a}..{b} -- {GH_ROOT}"
    assert fc.parse_fetch_command(cmd).commit_range == (a, b)
    from neptune_memory.backfill import register
    assert register.code_command(GH_ROOT, "main", None, commit_range=f"{a}..{b}") == cmd
    for bad in (f"{a}...{b}", f"{a}..{a}", f"{a[:7]}..{b}", f"{a}", f"{a}..{b}..{a}"):
        with pytest.raises(fc.ArgvRejected):
            fc.canonical_fetch_command(GH_ROOT, "main", None, commit_range=bad)
    with pytest.raises(fc.ArgvRejected):
        fc.canonical_fetch_command(GH_ROOT, "main", None, commit_range=f"{a}..{b}",
                                   max_units=3)


def test_commit_range_lists_the_same_commits_whatever_the_head(repo, tmp_path):
    """A pinned range lists exactly its commits, so a new commit on the
    branch never changes what a run reads: the range's
    commits, the tip is the newest change, and a watermark inside the range
    lists the rest of it only."""
    c = repo.commits
    f = _range_fetcher(repo, tmp_path, c["c03"], c["c08"])
    want = [c[f"c{k:02d}"] for k in range(4, 9)]
    assert [u.unit_id for u in f.list_units()] == want
    assert f.newest_change() == c["c08"]
    assert [u.unit_id for u in f.list_units(wm=c["c06"])] == want[3:]
    assert f.list_units(wm=c["c08"]) == []


def test_commit_range_off_the_branch_is_history_rewritten(repo, tmp_path):
    from neptune_memory.backfill.watermark_kinds import HistoryRewritten
    c = repo.commits
    with pytest.raises(HistoryRewritten):
        _range_fetcher(repo, tmp_path, c["c08"], c["c03"]).list_units()
    with pytest.raises(HistoryRewritten):
        _range_fetcher(repo, tmp_path / "b", c["c03"], c["c08"]).list_units(wm=c["c10"])
    # A side-branch commit (reached through the merge's
    # second parent) is not on the first-parent line, as tip, base or position.
    s1 = repo.side[0]
    with pytest.raises(HistoryRewritten):
        _range_fetcher(repo, tmp_path / "c", c["c03"], s1).list_units()
    with pytest.raises(HistoryRewritten):
        _range_fetcher(repo, tmp_path / "d", s1, c["c10"]).list_units()
    with pytest.raises(HistoryRewritten):
        _range_fetcher(repo, tmp_path / "e", c["c03"], c["c10"]).list_units(wm=s1)


# ── --commit-range takes short commit ids ─────────────────────────────────

class _NoGit(fc.GitRunner):
    def call(self, args, timeout=None):
        raise AssertionError("no git call for two full ids")


class _Stderr(fc.GitRunner):
    """A runner whose rev-parse fails with ``stderr`` (git 2.47's words)."""

    def __init__(self, stderr):
        super().__init__(source_key="code:pkg")
        self.stderr = stderr

    def call(self, args, timeout=None):
        return subprocess.CompletedProcess(args, 128, stdout="", stderr=self.stderr)


def test_resolve_writes_a_short_id_out_in_full(repo, tmp_path):
    c = repo.commits
    f = _fetcher(repo, tmp_path)
    f.fetch()
    assert f.resolve(c["c03"][:12]) == c["c03"]
    assert f.resolve(c["c08"][:7]) == c["c08"]
    assert f.resolve(c["c08"]) == c["c08"]
    with pytest.raises(fc.CommitUnknown):
        f.resolve("deadbee")
    for bad in ("abc", "c03", "-" + c["c03"][:8], "G" * 8):
        with pytest.raises(fc.ArgvRejected):
            f.resolve(bad)


def test_an_ambiguous_short_id_is_refused_clearly(tmp_path):
    args = fc.CodeArgs(root_id=GH_ROOT, branch="main", remote=GH_SSH, argv=())
    amb = ("error: short object ID 03c5abc is ambiguous\nhint: The candidates are:\n"
           "fatal: Needed a single revision\n")
    f = fc.CodeFetcher(args, tmp_path / "m.git", runner=_Stderr(amb))
    with pytest.raises(fc.CommitAmbiguous) as exc:
        f.resolve("03c5abc")
    assert exc.value.commit == "03c5abc" and isinstance(exc.value, fc.ArgvRejected)
    f = fc.CodeFetcher(args, tmp_path / "m.git",
                       runner=_Stderr("fatal: Needed a single revision\n"))
    with pytest.raises(fc.CommitUnknown):
        f.resolve("03c5abc")
    f = fc.CodeFetcher(args, tmp_path / "m.git", runner=_Stderr("fatal: mirror is broken\n"))
    with pytest.raises(fc.GitError):
        f.resolve("03c5abc")


def test_resolve_commit_range(repo, tmp_path, monkeypatch):
    """Two full ids come back as given with no git call; short ones are
    looked up in the source's mirror; the stored command holds full ids."""
    c = repo.commits
    full = f"{c['c03']}..{c['c08']}"
    assert fc.resolve_commit_range(full, GH_ROOT, runner=_NoGit()) == full
    for bad in (f"{c['c03'][:6]}..{c['c08']}", f"{c['c03']}...{c['c08']}", c["c03"]):
        with pytest.raises(fc.ArgvRejected):
            fc.resolve_commit_range(bad, GH_ROOT, runner=_NoGit())
    local = _fetcher(repo, tmp_path)
    seen = []

    def from_reg(reg, mirror_root=None, runner=None):
        seen.append(reg["fetch_command"])
        return local
    monkeypatch.setattr(fc.CodeFetcher, "from_registration", staticmethod(from_reg))
    short = f"{c['c03'][:12]}..{c['c08'][:9]}"
    assert fc.resolve_commit_range(short, GH_ROOT) == full
    assert seen == [fc.canonical_fetch_command(GH_ROOT)]
    assert fc.parse_fetch_command(fc.canonical_fetch_command(
        GH_ROOT, commit_range=fc.resolve_commit_range(short, GH_ROOT))).commit_range == \
        (c["c03"], c["c08"])


@pytest.mark.parametrize("exc,code,line", [
    (fc.CommitAmbiguous("1234567"), 1, "RANGE_AMBIGUOUS"),
    (fc.CommitUnknown("1234567"), 1, "RANGE_UNKNOWN"),
    (fc.ArgvRejected("bad"), 1, "BAD_CODE"),
    (fc.GitError("hung"), 1, "ROOT_NOT_CHECKED"),
    (fc.GitMissing(), 1, "GIT_MISSING"),
    # A GitHub root's sign-in is gh's; its refusal names that sign-in.
    (AuthExpired("github", f"code:{GH_ROOT}", "refused"), 4, "GITHUB_SIGNIN"),
    (fc.GitHubNotFound(f"code:{GH_ROOT}"), 1, "GITHUB_NOT_FOUND"),
])
def test_register_refuses_an_ambiguous_or_unknown_short_id(exc, code, line, capsys):
    """A short id that matches several commits, or none, is refused with its
    own owner line before anything is read or written. With ``--branch``
    given, the ids are written out before the session is read."""
    import argparse
    from neptune_memory.backfill import cli, register

    class D(register.Deps):
        def resolve_commit_range(self, root, branch, remote, value):
            raise exc

        def session(self):
            raise AssertionError("refused before the session is read")

    ctx = cli.Context(verb="register", args=argparse.Namespace(scope="S-0000abcd"),
                      scope_iri="https://g.example/scope/S-0000abcd", environ={},
                      extra=["--adapter", "code", "--root", GH_ROOT, "--branch", "main",
                             "--commit-range", "1234567..89abcde"], out=sys.stdout)
    assert register.handler(ctx, deps=D()) == code
    out = capsys.readouterr().out
    # GIT_MISSING is the code fetcher's own line; the rest are register's.
    assert getattr(register, line, None) or getattr(fc, line)
    assert (getattr(register, line, None) or getattr(fc, line)) in out and owner_text_ok(out)
    assert "Give more of its characters" in register.RANGE_AMBIGUOUS



def test_a_refused_root_on_the_commit_range_path_is_named(capsys):
    """A folder root refused while the short ids are written out in full
    (``_resolve_range``) gets the same line as on the plain path. A folder
    laid out by host is shown its github.com/<owner>/<name> form; another
    folder gets no guess."""
    import argparse
    from neptune_memory.backfill import cli, register

    class D(register.Deps):
        def resolve_commit_range(self, root, branch, remote, value):
            fc.validate_root(root)
            raise AssertionError("the folder root was accepted")

    for folder, example in (("/home/me/src/hello", None),
                            ("/home/me/src/github.com/octo-org/hello",
                             "(for example --root github.com/octo-org/hello).")):
        ctx = cli.Context(verb="register", args=argparse.Namespace(scope="S-0000abcd"),
                          scope_iri="https://g.example/scope/S-0000abcd", environ={},
                          extra=["--adapter", "code", "--root", folder, "--branch", "main",
                                 "--commit-range", "1234567..89abcde"], out=sys.stdout)
        assert register.handler(ctx, deps=D()) == 1
        lines = capsys.readouterr().out.splitlines()
        assert lines[0] == register.BAD_CODE and len(lines) == 2 and owner_text_ok(lines[1])
        assert lines[1] == register.code_root_hint(folder)
        assert "is a folder on this computer" in lines[1]
        if example:
            assert lines[1].endswith(example)
        else:
            assert "for example" not in lines[1]


# ── the sources step says which identity a code source takes ──────────────
# An agent that records the repository's local folder as a code source's
# root_id is refused by register. Both places that define root_id for the
# agent (INDEX.md's sources answer shape and the sources entry's agent_note)
# name the accepted form, and the form they name is the one the code grammar
# accepts.

_SKILL = ROOT / "integrations" / "kirocrew" / "skills" / "neptune-memory-bootstrap"
_V2_INDEX = _SKILL / "sops" / "backfill-v2" / "INDEX.md"


def _code_root_sentence(text: str) -> str:
    hits = [s for s in re.split(r"(?<=\.)\s+", text)
            if "root_id" in s and "never a folder" in s]
    assert len(hits) == 1, hits
    return hits[0]


def _sources_note() -> str:
    doc = json.loads((_SKILL / "resources" / "interview.json").read_text(encoding="utf-8"))
    sources, = (e for e in doc["sets"]["bootstrap"] if e["id"] == "sources")
    return sources["agent_note"]


@pytest.mark.parametrize("where", ["index", "agent_note"])
def test_sources_step_names_the_code_identity_register_accepts(where):
    text = _V2_INDEX.read_text(encoding="utf-8") if where == "index" else _sources_note()
    sent = _code_root_sentence(text)
    if where == "index":
        assert re.search(r"`code`", sent)
    gh = re.search(r"`?(github\.com/<owner>/<name>)`?", sent).group(1)
    filled = gh.replace("<owner>", "octo-org").replace("<name>", "hello")
    assert fc.validate_root(filled) == filled and fc.github_repo(filled) == "octo-org/hello"
    # It names the refused shapes (a local folder, a clone address), and the
    # grammar refuses them.
    assert re.search(r"\bnever a folder on this computer\b", sent)
    assert "clone address" in sent
    for refused in ("/tmp/pytest-of-root/pytest-1/git-host/repo.git",
                    "https://github.com/octo-org/hello.git", "git@github.com:octo-org/hello.git"):
        with pytest.raises(fc.ArgvRejected):
            fc.validate_root(refused)
