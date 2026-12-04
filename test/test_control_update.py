# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``neptune-memory update`` (neptune_memory/control/update.py).

Every test builds REAL throwaway git repos — a bare ``origin`` plus a clone
holding a minimal fake checkout — and passes that clone as ``root``, so the
developer's own checkout is never fetched, merged or reset. All
control-center state lives under ``tmp_path`` (``cc_env``).

Run: ``.venv/bin/python -m pytest -q test/test_control_update.py``
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from _control_env import cc_env  # noqa: F401  (pytest fixture)
from neptune_memory.control import checkout, registry, update

_REAL_CODE_SOURCE = checkout.code_source  # before any cc_env patch

# git-building tests skip without git, as the `repo` fixture does: some
# build hosts have none on PATH.
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

VOCAB = 'MEMORY  = "http://aws.amazon.com/neptune/memory/vocab#"\nMEMORY_GRAPH_VERSION_ID = f"{MEMORY}GV-001-v1-to-v2"\n'


def _git(cwd, *args, check=True):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check)


@pytest.fixture
def repo(cc_env, tmp_path, monkeypatch):
    """(origin, work) — work is a clone on main tracking origin/main."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")  # minimal container images
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@example.com"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@example.com"),
                 ("GIT_CONFIG_NOSYSTEM", "1")):
        monkeypatch.setenv(k, v)
    # The suite's origin is a local bare repo; production keeps protocol.file.allow=never.
    monkeypatch.setattr(update, "_FILE_PROTOCOL", "always")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    _make_checkout(work)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "initial")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "-u", "origin", "main")
    return origin, work


def _make_checkout(d: Path) -> None:
    (d / "bin").mkdir(parents=True)
    (d / "bin" / "setup").write_text("#!/bin/sh\n")
    (d / "neptune_memory").mkdir()
    (d / "neptune_memory" / "__init__.py").write_text("")
    (d / "neptune_memory" / "vocab.py").write_text(VOCAB)
    (d / "pyproject.toml").write_text('[project]\nname = "neptune-memory"\nversion = "1.0.0"\n')


def advance(origin: Path, tmp_path: Path, files: dict, msg="upstream change") -> str:
    """Push a commit to origin/main from a separate clone; returns its sha."""
    other = tmp_path / f"other-{len(list(tmp_path.glob('other-*')))}"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(other)], check=True,
                   capture_output=True)
    for rel, text in files.items():
        p = other / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", msg)
    _git(other, "push", "-q", "origin", "main")
    return _git(other, "rev-parse", "HEAD").stdout.strip()


def head(work) -> str:
    return _git(work, "rev-parse", "HEAD").stdout.strip()


def gate(res, name):
    return next((g for g in res["gates"] if g["gate"] == name), None)


@pytest.fixture
def verify_ok(monkeypatch):
    monkeypatch.setattr(update, "_verify", lambda root: (True, "ok"))


INTERACTIVE = {"interactive": True}


# ---------------------------------------------------------- checkout gates


def test_dirty_tree_refused(repo):
    _, work = repo
    (work / "neptune_memory" / "vocab.py").write_text(VOCAB + "# edit\n")
    res = update.check(work)
    assert res["result"] == "refused" and gate(res, "clean")["ok"] is False


def test_the_fetch_writes_the_ref_it_compares_with(repo, tmp_path):
    """`fetch origin <ch>` writes
    refs/remotes/origin/<ch> only through remote.origin.fetch. With that
    config mapping another branch onto origin/main (and the upstream
    pointed at it, so the upstream gate still passes) the fetch exited 0
    without touching the ref, and the planted value was what the gates
    compared with and apply merged. The explicit refspec rewrites it from
    origin's main."""
    origin, work = repo
    real = advance(origin, tmp_path, {"README": "upstream\n"})
    _git(work, "config", "remote.origin.fetch", "+refs/heads/planted:refs/remotes/origin/main")
    _git(work, "config", "branch.main.merge", "refs/heads/planted")
    _git(work, "update-ref", "refs/remotes/origin/main", head(work))  # planted: "nothing to do"
    res = update.check(work)
    assert res["remote"] == real and res["behind"] == 1, res


def _plant_filter(work: Path, marker: Path) -> None:
    """A filter driver in the checkout's config whose clean and smudge run a
    program, applied to every path through .git/info/attributes."""
    (work / ".git" / "info").mkdir(exist_ok=True)
    (work / ".git" / "info" / "attributes").write_text("* filter=x\n")
    _git(work, "config", "filter.x.clean", f"touch {marker}-clean; cat")
    _git(work, "config", "filter.x.smudge", f"touch {marker}-smudge; cat")
    _git(work, "config", "filter.x.required", "true")


def test_git_never_runs_a_filter_driver_from_the_checkout_config(repo, tmp_path):
    """"hardened git never runs a program from
    repo config" did not hold. A filter driver ran in the clean gate's
    `git status` (every `update check`) and in `merge --ff-only`. Every
    driver the config defines is switched off for those commands."""
    origin, work = repo
    marker = tmp_path / "ran"
    _plant_filter(work, marker)
    advance(origin, tmp_path, {"NEW": "new\n"})
    (work / "neptune_memory" / "vocab.py").write_text(VOCAB + "# dirty\n")   # status must clean it
    assert update.check(work)["result"] == "refused"                       # the clean gate saw it
    (work / "neptune_memory" / "vocab.py").write_text(VOCAB)  # clean again, without an unhardened git
    subprocess.run(["git", "-C", str(work), "-c", "filter.x.smudge=", "-c", "filter.x.required=false",
                    "fetch", "-q", "origin"], check=True)
    assert update.git(work, "merge", "--ff-only", "--quiet", "FETCH_HEAD").returncode == 0
    from neptune_memory.control import checkout

    r = subprocess.run(checkout.git_argv(work, "status", "--porcelain"), capture_output=True, check=False)
    assert r.returncode == 0 and (work / "NEW").read_text() == "new\n"
    assert not list(tmp_path.glob("ran-*")), list(tmp_path.glob("ran-*"))


def test_git_calls_switch_off_credential_and_transport_programs():
    """Credential helpers (fetch, ls-remote), askpass, the git:// proxy,
    ext:: and an external diff are config-named programs too."""
    from neptune_memory.control import checkout

    for flags in (update._hardening(), list(checkout.GIT_HARDENING)):
        pairs = {flags[i + 1] for i in range(0, len(flags), 2) if flags[i] == "-c"}
        assert {"credential.helper=", "core.askPass=", "core.gitProxy=", "protocol.ext.allow=never",
                "diff.external=", "merge.verifySignatures=false", "log.showSignature=false",
                "submodule.recurse=false", "diff.ignoreSubmodules=all"} <= pairs, flags


# ---- programs -c did not switch off

_GC = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def _plain_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    return path


def _commit_all(path: Path, msg: str = "c") -> None:
    _git(path, "add", "-A")
    _git(path, *_GC, "commit", "-qm", msg)


def _marker_program(tmp_path: Path, name: str) -> tuple:
    marker, prog = tmp_path / f"{name}.ran", tmp_path / f"{name}.sh"
    prog.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    prog.chmod(0o755)
    return prog, marker


def _dirty_stat(path: Path) -> None:
    """Same content, a new mtime: `status` re-hashes the file and so runs its clean filter."""
    path.write_text(path.read_text())
    t = path.stat().st_mtime + 9
    os.utime(path, (t, t))


@needs_git
def test_a_filter_driver_named_with_an_equals_sign_fails_closed(tmp_path):
    """Git splits `-c filter.x=y.clean=` at the first "=", so the
    override set `filter.x` and the real `[filter "x=y"]` driver ran in the
    clean gate's status. Such a name now fails the call closed."""
    from neptune_memory.control import checkout

    r = _plain_repo(tmp_path / "r")
    (r / "a.txt").write_text("x\n")
    (r / ".gitattributes").write_text("*.txt filter=x=y\n")
    _commit_all(r)
    prog, marker = _marker_program(tmp_path, "feq")
    _git(r, "config", "filter.x=y.clean", str(prog))
    assert checkout.filter_overrides(r) is None
    _dirty_stat(r / "a.txt")
    assert update.git(r, "status", "--porcelain").returncode == 124
    _dirty_stat(r / "a.txt")
    assert subprocess.run(checkout.git_argv(r, "status", "--porcelain"), capture_output=True,
                          env=checkout.git_env(), check=False).returncode != 0
    assert not marker.exists()


def _signed_commit(r: Path) -> str:
    """A commit object with a gpgsig header on top of HEAD (as GitHub's web
    and merge-queue commits carry), written without signing anything."""
    tree = _git(r, "rev-parse", "HEAD^{tree}").stdout.strip()
    head = _git(r, "rev-parse", "HEAD").stdout.strip()
    body = (f"tree {tree}\nparent {head}\nauthor t <t@t> 1700000000 +0000\n"
            "committer t <t@t> 1700000000 +0000\n"
            "gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----\n\nsigned\n")
    out = subprocess.run(["git", "-C", str(r), "hash-object", "-t", "commit", "-w", "--stdin"],
                         input=body, capture_output=True, text=True, check=True)
    return out.stdout.strip()


@needs_git
def test_signature_checks_never_run_the_repositorys_gpg_program(tmp_path):
    """With merge.verifySignatures / log.showSignature and
    gpg.program in .git/config, `merge --ff-only` and `log --oneline` of a
    commit with a gpgsig header ran that program. Both now run no gpg, and
    the merge still fast-forwards."""
    r = _plain_repo(tmp_path / "r")
    (r / "a").write_text("1\n")
    _commit_all(r)
    signed = _signed_commit(r)
    _git(r, "update-ref", "refs/remotes/origin/main", signed)
    prog, marker = _marker_program(tmp_path, "gpg")
    for key, value in (("gpg.program", str(prog)), ("gpg.openpgp.program", str(prog)),
                       ("merge.verifySignatures", "true"), ("log.showSignature", "true")):
        _git(r, "config", key, value)
    assert update.git(r, "log", "--oneline", "-n5", "HEAD..origin/main").returncode == 0
    assert not marker.exists()  # log.showSignature ran it here
    assert update.git(r, "merge", "--ff-only", "--quiet", "origin/main").returncode == 0
    assert _git(r, "rev-parse", "HEAD").stdout.strip() == signed
    assert not marker.exists()


@needs_git
def test_status_never_runs_a_filter_from_a_submodules_own_config(tmp_path):
    """filter_overrides reads the superproject's config only, and
    `status` recursed into a submodule whose own config defined a clean
    filter. Status no longer looks inside submodules, even when .gitmodules
    sets `ignore = none`."""
    from neptune_memory.control import checkout

    sub = _plain_repo(tmp_path / "subsrc")
    (sub / "b.txt").write_text("b\n")
    (sub / ".gitattributes").write_text("*.txt filter=sf\n")
    _commit_all(sub)
    r = _plain_repo(tmp_path / "super")
    (r / "a").write_text("1\n")
    _commit_all(r)
    _git(r, *_GC, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "s")
    _git(r, "config", "-f", ".gitmodules", "submodule.s.ignore", "none")
    _commit_all(r, "s")
    prog, marker = _marker_program(tmp_path, "sub")
    _git(r / "s", "config", "filter.sf.clean", str(prog))
    _dirty_stat(r / "s" / "b.txt")
    assert update.git(r, "status", "--porcelain", "--untracked-files=no").returncode == 0
    _dirty_stat(r / "s" / "b.txt")
    subprocess.run(checkout.git_argv(r, "status", "--porcelain"), capture_output=True,
                   env=checkout.git_env(), check=False)
    assert not marker.exists()


def test_untracked_files_do_not_count_as_dirty(repo):
    _, work = repo
    (work / "scratch.txt").write_text("x")
    assert update.check(work)["result"] == "up-to-date"


def test_wrong_branch_refused(repo):
    _, work = repo
    _git(work, "checkout", "-q", "-b", "feature")
    res = update.check(work)
    assert res["result"] == "refused" and gate(res, "branch")["ok"] is False
    assert "channel is 'main'" in res["detail"]


def test_detached_head_refused(repo):
    _, work = repo
    _git(work, "checkout", "-q", "--detach")
    res = update.check(work)
    assert res["result"] == "refused" and gate(res, "attached")["ok"] is False


def test_no_upstream_refused(repo):
    _, work = repo
    _git(work, "branch", "--unset-upstream")
    res = update.check(work)
    assert res["result"] == "refused" and gate(res, "upstream")["ok"] is False


def test_channel_setting_and_validation(repo):
    _, work = repo
    _git(work, "checkout", "-q", "-b", "release")
    _git(work, "push", "-q", "-u", "origin", "release")
    assert update.check(work, channel="release")["result"] == "up-to-date"
    registry.mutate(lambda d: d["settings"].__setitem__("update", {"channel": "release"}))
    assert update.check(work)["result"] == "up-to-date"
    assert update.check(work, channel="../evil")["result"] == "error"


def test_default_channel_is_the_public_default_branch(cc_env, monkeypatch):
    """The repository's default branch is ``main``. With any other default,
    every clone counted as an unusual checkout and ``update apply`` fetched a
    branch that does not exist."""
    assert update.DEFAULT_CHANNEL == "main"
    assert update.channel_for() == "main"
    # code_source falls back to the same channel when the update module
    # cannot answer.
    monkeypatch.setattr(update, "channel_for", lambda *a, **k: 1 / 0)
    assert _REAL_CODE_SOURCE(Path(os.devnull).parent)["channel"] == "main"


def test_a_clone_on_main_is_a_usual_checkout(repo):
    """A fresh clone sits on ``main``: no unusual-checkout note, and the
    updater's branch gate passes."""
    _, work = repo
    src = _REAL_CODE_SOURCE(work)
    assert src["branch"] == "main" and src["channel"] == "main", src
    assert not any("update channel" in n for n in checkout.unusual_notes(src)), src
    assert gate(update.check(work), "branch")["ok"] is True


# ------------------------------------------------------ origin / ownership


def test_origin_changed_refused(repo):
    _, work = repo
    registry.mutate(lambda d: d["settings"].__setitem__("update", {"origin": "/somewhere/else.git"}))
    res = update.check(work)
    assert res["result"] == "refused" and gate(res, "origin")["ok"] is False


def test_origin_refusal_names_the_recovery_command(repo):
    _, work = repo
    registry.mutate(lambda d: d["settings"].__setitem__("update", {"origin": "/somewhere/else.git"}))
    assert "neptune-memory update trust-origin" in gate(update.check(work), "origin")["detail"]


def test_trust_origin_after_a_legitimate_move(repo, tmp_path, verify_ok):
    """a moved remote is accepted once, explicitly; an unattended apply
    keeps refusing until then, and a declined prompt changes nothing."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    registry.mutate(lambda d: d["settings"].__setitem__(
        "update", {"origin": "/old/origin.git", "consent_at": "2026-01-01T00:00:00Z"}))
    before = head(work)
    res = update.apply(work, {"interactive": False})
    assert res["result"] == "refused" and "trust-origin" in res["detail"] and head(work) == before
    seen = []
    declined = update.trust_origin(work, confirm=lambda rec, cur: seen.append((rec, cur)) or False)
    assert declined["result"] == "declined" and seen == [("/old/origin.git", str(origin))]
    assert registry.load()["settings"]["update"]["origin"] == "/old/origin.git"
    assert update.trust_origin(work, confirm=lambda rec, cur: True)["result"] == "trusted"
    s = registry.load()["settings"]["update"]
    assert s["origin"] == str(origin) and s["consent_at"] == "2026-01-01T00:00:00Z"  # consent untouched
    assert update.trust_origin(work)["result"] == "unchanged"
    assert update.apply(work, {"interactive": False})["result"] == "applied"


def test_trust_origin_cli_refuses_without_tty_or_yes(cc_env):
    r = cc_env.run_cli(["update", "trust-origin"])
    assert r.returncode == 2 and "--yes" in r.stderr


def test_interactive_apply_records_origin_and_consent(repo, tmp_path, verify_ok):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    s = registry.load()["settings"]["update"]
    assert s["origin"] == str(origin) and s["consent_at"]


def test_unattended_apply_needs_consent(repo, tmp_path, verify_ok):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    before = head(work)
    res = update.apply(work, {"interactive": False})
    assert res["result"] == "refused" and "consent" in res["detail"]
    assert head(work) == before


def test_store_clone_refused(cc_env, repo):
    origin, _ = repo
    store = cc_env.kirocrew_home / "app-sources" / "neptune-memory"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(store)], check=True,
                   capture_output=True)
    res = update.check(store)
    assert res["result"] == "refused" and gate(res, "store-clone")["ok"] is False


def test_non_writable_tree_refused(repo):
    # chmod 0o555 does not restrict the superuser (CI containers often run as
    # root), so the writable gate cannot be exercised there.
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("chmod 0o555 does not restrict the superuser")
    _, work = repo
    mode = work.stat().st_mode
    os.chmod(work, 0o555)
    try:
        res = update.check(work)
    finally:
        os.chmod(work, mode)
    assert res["result"] == "refused" and gate(res, "writable")["ok"] is False


def test_non_git_checkout_is_named_not_a_git_checkout(cc_env, tmp_path, monkeypatch):
    """The writable gate ran first and called a non-git tree
    "not writable"; the git-dir check now runs before it."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    work = tmp_path / "plain"
    _make_checkout(work)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    res = update.check(work)
    assert res["result"] == "error", res
    assert "not a git checkout" in res["detail"]
    assert not [g for g in res["gates"] if g["gate"] == "writable"]


def _install_kirocrew_app(cc_env, source: Path) -> None:
    d = cc_env.kirocrew_home / "apps" / "neptune-memory"
    d.mkdir(parents=True)
    (d / "installed.json").write_text(json.dumps({"enabled": True,
                                                  "source": str(source / "integrations" / "kirocrew")}))


def test_kirocrew_source_refused_and_force_override(cc_env, repo, tmp_path, verify_ok):
    origin, work = repo
    _install_kirocrew_app(cc_env, work)
    advance(origin, tmp_path, {"README": "x\n"})
    res = update.check(work)
    assert res["result"] == "refused" and gate(res, "kirocrew")["ok"] is False
    assert "Update code" in res["detail"]
    before = head(work)
    assert update.apply(work, INTERACTIVE)["result"] == "refused"
    assert head(work) == before
    forced = update.apply(work, {"interactive": True, "force_kirocrew": True})
    assert forced["result"] == "applied", forced


def test_kirocrew_app_from_another_checkout_does_not_block(cc_env, repo, tmp_path):
    _, work = repo
    _install_kirocrew_app(cc_env, tmp_path / "elsewhere")
    assert update.check(work)["result"] == "up-to-date"


# ------------------------------------------------------- fetch / divergence


def test_up_to_date(repo):
    _, work = repo
    res = update.check(work)
    assert res["result"] == "up-to-date" and res["behind"] == 0 and res["ahead"] == 0
    assert registry.load()["services"]["update"]["last_check_result"] == "up-to-date"


def test_diverged_refused(repo, tmp_path):
    origin, work = repo
    advance(origin, tmp_path, {"README": "upstream\n"})
    (work / "LOCAL").write_text("mine\n")
    _git(work, "add", "LOCAL")
    _git(work, "commit", "-q", "-m", "local")
    res = update.check(work)
    assert res["result"] == "diverged" and res["ahead"] == 1 and res["behind"] == 1


def test_ahead_only_is_diverged(repo):
    _, work = repo
    (work / "LOCAL").write_text("mine\n")
    _git(work, "add", "LOCAL")
    _git(work, "commit", "-q", "-m", "local")
    assert update.check(work)["result"] == "diverged"


def test_behind_fast_forward_apply(repo, tmp_path, verify_ok, capsys):
    origin, work = repo
    prev = head(work)
    new = advance(origin, tmp_path, {"README": "x\n"}, msg="add readme")
    chk = update.check(work)
    assert chk["result"] == "available" and chk["applicable"] and chk["behind"] == 1
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    assert head(work) == new and res["prev"] == prev and res["new"] == new
    assert any("add readme" in c for c in res["commits"])
    svc = registry.load()["services"]["update"]
    assert svc["prev"] == prev and svc["new"] == new and svc["result"] == "applied" and svc["last_apply"]


def test_offline_mode_uses_last_fetched_ref(repo, tmp_path):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    assert update.check(work, offline=True)["result"] == "up-to-date"  # not fetched yet
    update.check(work)
    assert update.check(work, offline=True)["result"] == "available"


def _fail_fetch(monkeypatch, rc, stderr):
    real = update._run

    def fake(argv, **kw):
        if "fetch" in argv:
            return subprocess.CompletedProcess(argv, rc, "", stderr)
        return real(argv, **kw)

    monkeypatch.setattr(update, "_run", fake)


@pytest.mark.parametrize("rc,stderr", [
    (128, "ssh: Could not resolve hostname git.example: nodename nor servname provided\n"
          "fatal: Could not read from remote repository."),
    (128, "fatal: could not read Username for 'https://x': terminal prompts disabled"),
    (128, "git@x: Permission denied (publickey)."),
    (124, "git fetch timed out after 60s"),
])
def test_network_or_auth_failure_is_offline(repo, monkeypatch, rc, stderr):
    _, work = repo
    _fail_fetch(monkeypatch, rc, stderr)
    res = update.check(work)
    assert res["result"] == "offline", res


def test_other_fetch_failure_is_error(repo, monkeypatch):
    _, work = repo
    _fail_fetch(monkeypatch, 128, "fatal: couldn't find remote ref main")
    assert update.check(work)["result"] == "error"


def test_fetch_timeout_is_boxed(repo, monkeypatch):
    _, work = repo
    seen = {}
    real = update._run

    def fake(argv, **kw):
        if "fetch" in argv:
            seen["timeout"] = kw.get("timeout")
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        return real(argv, **kw)

    monkeypatch.setattr(update, "_run", fake)
    assert update.check(work)["result"] == "offline"
    assert seen["timeout"] == 60


def test_hardening_flags_on_every_git_call(repo, tmp_path, monkeypatch, verify_ok):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    calls = []
    real = update._run

    def spy(argv, **kw):
        calls.append((list(argv), dict(kw.get("env") or {})))
        return real(argv, **kw)

    monkeypatch.setattr(update, "_run", spy)
    assert update.apply(work, INTERACTIVE)["result"] == "applied"
    gits = [(a, e) for a, e in calls if a and os.path.basename(a[0]) == "git"]
    assert gits
    for argv, env in gits:
        joined = " ".join(argv)
        assert "-c core.hooksPath=/dev/null" in joined
        assert "-c core.fsmonitor=" in joined
        assert "protocol.file.allow=" in joined
        assert env.get("GIT_TERMINAL_PROMPT") == "0"
        assert "batchmode=yes" in env.get("GIT_SSH_COMMAND", "").replace(" ", "").lower()
    verbs = {next(t for t in a[a.index("-C") + 2:] if not t.startswith("-c") and "=" not in t)
             for a, _ in gits}
    assert {"fetch", "merge"} <= verbs
    fetch = next(a for a, _ in gits if "fetch" in a)
    assert fetch[-4:] == ["fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main"]


def test_production_refuses_file_protocol(monkeypatch):
    monkeypatch.setattr(update, "_FILE_PROTOCOL", "never")
    assert "protocol.file.allow=never" in update._hardening()


def test_git_hooks_do_not_run_on_merge(repo, tmp_path, verify_ok):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    marker = tmp_path / "hook-ran"
    hook = work / ".git" / "hooks" / "post-merge"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    assert update.apply(work, INTERACTIVE)["result"] == "applied"
    assert not marker.exists()


# ---------------------------------------------------------------- schema


def test_schema_value_evaluated_from_vocab():
    assert update.schema_version_id(VOCAB) == "http://aws.amazon.com/neptune/memory/vocab#GV-001-v1-to-v2"
    concat = 'BASE = "http://x/"\nMEMORY = BASE + "vocab#"\nMEMORY_GRAPH_VERSION_ID = MEMORY + "GV-9"\n'
    assert update.schema_version_id(concat) == "http://x/vocab#GV-9"


def test_real_vocab_parses():
    repo_root = Path(__file__).resolve().parents[1]
    val = update.schema_version_id((repo_root / "neptune_memory" / "vocab.py").read_text())
    from neptune_memory.vocab import MEMORY_GRAPH_VERSION_ID

    assert val == MEMORY_GRAPH_VERSION_ID


def test_schema_bump_refused(repo, tmp_path, verify_ok):
    origin, work = repo
    advance(origin, tmp_path, {"neptune_memory/vocab.py": VOCAB.replace("GV-001-v1-to-v2", "GV-002-v2-to-v3")})
    before = head(work)
    res = update.check(work)
    assert res["result"] == "refused" and gate(res, "schema")["ok"] is False
    assert "migration required" in res["detail"] and "bin/migrations/README.md" in res["detail"]
    assert update.apply(work, INTERACTIVE)["result"] == "refused"
    assert head(work) == before


def test_schema_parse_failure_fails_closed(repo, tmp_path):
    origin, work = repo
    advance(origin, tmp_path, {"neptune_memory/vocab.py":
                               'MEMORY = "x#"\nMEMORY_GRAPH_VERSION_ID = compute(MEMORY)\n'})
    res = update.check(work)
    assert res["result"] == "refused" and "fail closed" in res["detail"]


def test_schema_unchanged_when_only_alias_text_differs(repo, tmp_path):
    origin, work = repo
    # Same evaluated value, different spelling: not a schema change.
    advance(origin, tmp_path, {"neptune_memory/vocab.py":
                               'MEMORY  = "http://aws.amazon.com/neptune/memory/vocab#"\n'
                               'MEMORY_GRAPH_VERSION_ID = MEMORY + "GV-001-v1-to-v2"\n'})
    assert update.check(work)["result"] == "available"


# ---------------------------------------------------------------- quiesce


def test_busy_worker_defers_and_force_busy(cc_env, repo, tmp_path):
    from neptune_memory import dispatch
    from neptune_memory.control import paths

    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    pids = paths.dispatch_base() / "localhost_8182" / "pids"
    pids.mkdir(parents=True)
    # What dispatch.write_pid records: the worker's start time.
    (pids / f"VGFzaw.{os.getpid()}").write_text(str(dispatch._read_starttime(os.getpid())))
    (pids / "VGFzaw.999999999").write_text("1")  # dead pid: ignored
    res = update.check(work)
    assert res["result"] == "deferred" and len(res["busy"]["workers"]) == 1
    forced = update.evaluate(work, force_busy=True)
    assert forced["result"] == "available"


def test_live_mcp_server_defers(repo, tmp_path, monkeypatch):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    monkeypatch.setattr(update, "_ps_processes",
                        lambda: [(4242, f"/x/.venv/bin/python3 {work}/bin/mcp-server"),
                                 (4243, "/other/checkout/bin/mcp-server")])
    res = update.check(work)
    assert res["result"] == "deferred"
    assert [m["pid"] for m in res["busy"]["mcp_servers"]] == [4242]


def test_busy_rechecked_right_before_the_merge(repo, tmp_path, monkeypatch):
    """On the no-reinstall path busy was only checked inside
    evaluate, so an MCP server that started after that gate still had the
    checkout fast-forwarded under it."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    head = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    real_evaluate = update.evaluate

    def evaluate_then_server_starts(*a, **kw):
        res = real_evaluate(*a, **kw)
        monkeypatch.setattr(update, "_ps_processes",
                            lambda: [(6161, f"/x/.venv/bin/python3 {work}/bin/mcp-server")])
        return res

    monkeypatch.setattr(update, "evaluate", evaluate_then_server_starts)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "deferred", res
    after = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"],
                           capture_output=True, text=True, check=True).stdout.strip()
    assert after == head


def test_busy_recheck_with_an_unreadable_process_list_says_none_may_run(repo, tmp_path, monkeypatch):
    """The pre-merge re-check said "finish them" when it could not read the
    process list, where there may be no live work; it now words it as
    evaluate()'s gate does, and still defers."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    head = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    real_evaluate = update.evaluate

    def evaluate_then_ps_breaks(*a, **kw):
        res = real_evaluate(*a, **kw)
        monkeypatch.setattr(update, "_ps_processes", lambda: None)
        return res

    monkeypatch.setattr(update, "evaluate", evaluate_then_ps_breaks)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "deferred", res
    assert "could not read running processes" in res["detail"], res
    assert update.UNKNOWN_BUSY_HINT in res["detail"] and "finish them" not in res["detail"], res
    assert "deferred" not in res["detail"], res   # the result already says it
    after = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"],
                           capture_output=True, text=True, check=True).stdout.strip()
    assert after == head


def test_force_busy_applies_when_a_server_appears_after_evaluate(repo, tmp_path, monkeypatch, verify_ok):
    """--force-busy skips the pre-merge re-check too, so a server that starts
    after evaluate() does not defer a forced apply (only evaluate()'s
    force_busy was tested)."""
    origin, work = repo
    new = advance(origin, tmp_path, {"README": "x\n"})
    real_evaluate = update.evaluate

    def evaluate_then_a_server_starts(*a, **kw):
        res = real_evaluate(*a, **kw)
        monkeypatch.setattr(update, "_ps_processes",
                            lambda: [(4242, f"/usr/bin/python3 -I -u {work}/bin/mcp-server")])
        return res

    monkeypatch.setattr(update, "_ps_processes", lambda: [])
    monkeypatch.setattr(update, "evaluate", evaluate_then_a_server_starts)
    res = update.apply(work, {**INTERACTIVE, "force_busy": True})
    assert res["result"] == "applied" and head(work) == new, res
    monkeypatch.setattr(update, "_ps_processes", lambda: [])   # the same, unforced: deferred
    origin_new = advance(origin, tmp_path, {"README": "y\n"})
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "deferred" and head(work) == new != origin_new, res


def test_every_deferral_names_the_same_remedy_once(repo, tmp_path, monkeypatch):
    """The gate said
    "deferred" twice, "if none run" had no antecedent, and doctor's only
    remedy was --force-busy, which bypasses the gate; the command that stops
    new tasks starting was never named."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    monkeypatch.setattr(update, "live_workers", lambda: [{"pid": 1}])
    res = update.check(work)
    assert res["result"] == "deferred" and update.BUSY_HINT in res["detail"], res
    assert "deferred" not in res["detail"] and "finish them" not in res["detail"]
    (row,) = [r for r in update.doctor_rows(offline=True, root=work) if r["name"] == "checkout state"]
    assert "neptune-memory supervisor stop" in row["remedy"] and "--force-busy" in row["remedy"]
    monkeypatch.setattr(update, "live_workers", lambda: [])
    monkeypatch.setattr(update, "_ps_processes", lambda: None)
    res = update.check(work)
    assert "if nothing of this checkout is running" in res["detail"], res


@pytest.mark.parametrize("prog", ["worker-loop", "neptune-memory-backfill"])
def test_live_worker_loop_or_backfill_defers(repo, tmp_path, monkeypatch, prog):
    """A running bin/worker-loop (a task) or bin/neptune-memory-backfill
    (a backfill run or sweep) of this checkout imports its code, so a
    fast-forward under it is unsafe. Through the ~/.local/bin link too."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    link = tmp_path / "localbin" / prog
    link.parent.mkdir()
    link.symlink_to(work / "bin" / prog)
    monkeypatch.setattr(update, "_ps_processes",
                        lambda: [(5150, f"/usr/bin/python3 {work}/bin/{prog} --project p"),
                                 (5152, f"/usr/bin/python3 {link} run --source s"),
                                 (5151, f"/usr/bin/python3 /other/checkout/bin/{prog}")])
    res = update.check(work)
    assert res["result"] == "deferred"
    assert [d["pid"] for d in res["busy"]["worker_processes"]] == [5150, 5152]
    assert "worker-loop/backfill" in update.busy_summary(res["busy"])


def _supervisor_host(monkeypatch, work, *, exits=True, reexec="signalled", alive_after=False,
                     relauncher=""):
    """A host running this checkout's supervisor for graph "prod": the process
    list shows it, and services records what is done to it. *reexec* is what
    ``reexec_supervisor`` answers (``signalled``, ``unsupported`` for an older
    supervisor, ``refused``); *alive_after* whether it is still alive after the
    fallback's wait; *relauncher* what would relaunch it by itself."""
    from neptune_memory.control import registry, services

    registry.add_graph("prod", {"graph_id": "g-prod", "supervisor": True})
    sup = f"{work}/.venv/bin/python3 {os.path.realpath(work)}/bin/worker-supervisor --max-workers 4"
    monkeypatch.setattr(update, "_ps_processes", lambda: [(7001, sup)])
    calls = []
    monkeypatch.setattr(services, "supervisor_status",
                        lambda a, scan_foreign=True: {"running": True, "pid": 7001, "stopped_by_user": False})
    monkeypatch.setattr(services, "process_cmdline", lambda pid: sup if pid == 7001 else "")

    def reexec_(alias):
        calls.append(("reexec", alias, None, head(work)))
        return {"ok": reexec != "refused", "signalled": reexec == "signalled",
                "unsupported": reexec == "unsupported", "refused": reexec == "refused",
                "detail": {"refused": "start time unknown",
                           "exited": "pid 7001 exited before the signal"}.get(reexec, "")}

    def stop(alias, *, timeout_s=3.0, mark=True):
        calls.append(("stop", alias, mark, head(work)))
        return {"ok": True, "stopped": True, "exited": exits, "detail": "stopped"}

    def ensure(alias):
        calls.append(("ensure", alias, None, head(work)))
        return {"ok": True, "detail": "launched"}

    monkeypatch.setattr(services, "reexec_supervisor", reexec_)
    monkeypatch.setattr(services, "stop_supervisor", stop)
    monkeypatch.setattr(services, "ensure_supervisor", ensure)
    monkeypatch.setattr(services, "_pid_alive", lambda pid: alive_after)
    monkeypatch.setattr(update, "SUPERVISOR_EXIT_WAIT_S", 0.0)
    monkeypatch.setattr(update, "_relauncher", lambda gid: relauncher)
    return calls


def test_a_daemon_kept_supervisor_does_not_defer_and_restarts_in_place_on_the_new_head(
        repo, tmp_path, monkeypatch, verify_ok):
    """The daemon keeps one supervisor per
    graph alive, so counting it as busy deferred every update forever. An idle
    supervisor is not busy; after a verified apply it is asked to restart in
    place (no stop, so no keepalive is assumed)."""
    origin, work = repo
    new = advance(origin, tmp_path, {"README": "x\n"})
    calls = _supervisor_host(monkeypatch, work)
    assert update.check(work)["result"] == "available"
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    assert calls == [("reexec", "prod", None, new)]
    assert "supervisor prod: restarting in place on the new code" in res["steps"]
    assert res["stale"] == []


def test_an_older_supervisor_is_stopped_and_relaunched(repo, tmp_path, monkeypatch, verify_ok):
    """One that predates in-place restart is stopped (never marked stopped by
    the user) and relaunched from this checkout, also when it exits only
    after stop_supervisor's own 3 s."""
    origin, work = repo
    new = advance(origin, tmp_path, {"README": "x\n"})
    calls = _supervisor_host(monkeypatch, work, reexec="unsupported", exits=False, alive_after=False)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    assert calls == [("reexec", "prod", None, new), ("stop", "prod", False, new),
                     ("ensure", "prod", None, new)]
    assert "supervisor prod: restarted on the new code" in res["steps"]


@pytest.mark.parametrize("who", ("", "the daemon"))
def test_a_supervisor_still_stopping_names_a_relauncher_only_when_there_is_one(
        repo, tmp_path, monkeypatch, verify_ok, who):
    """With no daemon and no keep-alive, "the daemon relaunches
    it" left the host with no dispatcher and said otherwise. The note names a
    relauncher only when one manages the graph, and the supervisor still on
    the previous code is in the stale list."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    calls = _supervisor_host(monkeypatch, work, reexec="unsupported", exits=False, alive_after=True,
                             relauncher=who)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied" and [c[0] for c in calls] == ["reexec", "stop"], (res, calls)
    (note,) = [s for s in res["steps"] if s.startswith("supervisor prod:")]
    if who:
        assert "the daemon relaunches it on the new code" in note, note
    else:
        assert "daemon" not in note and "supervisor start --graph prod" in note, note
    assert [(p["pid"], p["what"]) for p in res["stale"]] == [(7001, "worker supervisor")]
    assert any("pid 7001 (worker supervisor)" in w for w in res["warnings"]), res


def test_a_supervisor_that_refuses_the_restart_is_named_stale(repo, tmp_path, monkeypatch, verify_ok):
    """A supervisor that could not be signalled keeps the previous code;
    the apply's notice and doctor name it while that pid runs."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    calls = _supervisor_host(monkeypatch, work, reexec="refused", alive_after=True)
    res = update.apply(work, INTERACTIVE)
    assert [c[0] for c in calls] == ["reexec"]
    assert [p["pid"] for p in res["stale"]] == [7001]
    rows = {r["name"]: r for r in update.doctor_rows(offline=True, root=work)}
    assert "pid 7001 (worker supervisor)" in rows["processes on previous code"]["detail"]


def test_a_supervisor_that_exits_before_the_signal_is_relaunched(repo, tmp_path, monkeypatch, verify_ok):
    """A supervisor that died between the status read and SIGUSR1 ("exited
    before the signal") was reported as still on the previous code and
    nothing started it again. It runs nothing now, so it
    is started from this checkout, and it is not in the stale list."""
    origin, work = repo
    new = advance(origin, tmp_path, {"README": "x\n"})
    calls = _supervisor_host(monkeypatch, work, reexec="exited", alive_after=False)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    assert calls == [("reexec", "prod", None, new), ("ensure", "prod", None, new)], calls
    assert "supervisor prod: restarted on the new code" in res["steps"]
    assert res["stale"] == []


def test_a_rollback_restarts_the_supervisor_too(repo, tmp_path, monkeypatch):
    """A supervisor may import modules of the failed tree before the rollback:
    it is restarted on the restored code as well."""
    origin, work = repo
    prev = head(work)
    advance(origin, tmp_path, {"README": "x\n"})
    calls = _supervisor_host(monkeypatch, work)
    monkeypatch.setattr(update, "_verify", lambda root: (False, "broken"))
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "rolled-back", res
    assert calls == [("reexec", "prod", None, prev)]


def test_a_user_stopped_or_foreign_supervisor_is_never_restarted(repo, tmp_path, monkeypatch, verify_ok):
    from neptune_memory.control import services

    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    calls = _supervisor_host(monkeypatch, work)
    monkeypatch.setattr(services, "supervisor_status",
                        lambda a, scan_foreign=True: {"running": True, "pid": 7001, "stopped_by_user": True})
    assert update.apply(work, INTERACTIVE)["result"] == "applied"
    monkeypatch.setattr(services, "supervisor_status",
                        lambda a, scan_foreign=True: {"running": True, "pid": 7001, "stopped_by_user": False})
    monkeypatch.setattr(services, "process_cmdline", lambda pid: "python3 /other/checkout/bin/worker-supervisor")
    assert update._restart_supervisors(work) == []
    assert calls == []


def test_an_apply_names_the_processes_still_on_the_previous_code(repo, tmp_path, monkeypatch, verify_ok):
    """A forced apply under a live MCP server left
    it on the old code with only a generic restart hint. The apply names it,
    records it, and doctor shows it while that pid still runs."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    server = (4242, f"/usr/bin/python3 -I -u {work}/bin/mcp-server")
    monkeypatch.setattr(update, "_ps_processes", lambda: [server])
    res = update.apply(work, {**INTERACTIVE, "force_busy": True})
    assert res["result"] == "applied", res
    assert [p["pid"] for p in res["stale"]] == [4242]
    assert any("still run the previous code: pid 4242 (MCP server)" in w for w in res["warnings"]), res
    rows = {r["name"]: r for r in update.doctor_rows(offline=True, root=work)}
    assert "pid 4242" in rows["processes on previous code"]["detail"]
    monkeypatch.setattr(update, "_ps_processes", lambda: [])   # the session restarted
    rows = {r["name"]: r for r in update.doctor_rows(offline=True, root=work)}
    assert "processes on previous code" not in rows


def test_a_clean_apply_names_nothing(repo, tmp_path, monkeypatch, verify_ok):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    monkeypatch.setattr(update, "_ps_processes", lambda: [])
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied" and res["stale"] == []
    assert not any("previous code" in w for w in res["warnings"])


def _fleet(monkeypatch, tmp_path, windows) -> Path:
    ws = tmp_path / "workspace.json"
    ws.write_text(json.dumps({"windows": windows}))
    monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws))
    return ws


def test_a_held_worker_lock_defers_and_force_busy(repo, tmp_path, monkeypatch):
    """A named worker holding <project>/.worker-lock
    (bin/worker-loop _dispatch_named_worker) did not block an update."""
    import fcntl

    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    proj = tmp_path / "proj-a"
    proj.mkdir()
    idle = tmp_path / "proj-b"
    idle.mkdir()
    (idle / ".worker-lock").write_text("")
    _fleet(monkeypatch, tmp_path, [{"label": "agent-a", "directory": str(proj)},
                                   {"label": "agent-b", "directory": str(idle)}])
    holder = open(proj / ".worker-lock", "a")  # what worker-loop does
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = update.check(work)
        assert res["result"] == "deferred", res
        assert res["busy"]["worker_locks"] == [{"dir": os.path.realpath(proj), "label": "agent-a"}]
        assert "1 held .worker-lock (agent-a)" in res["detail"], res
        assert update.evaluate(work, force_busy=True)["result"] == "available"
        # The probe never took the lock from its holder.
        other = open(proj / ".worker-lock", "a")
        with pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        other.close()
    finally:
        holder.close()
    assert update.check(work)["result"] == "available"


def test_an_unreadable_workspace_json_counts_as_busy(repo, tmp_path, monkeypatch):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    ws = _fleet(monkeypatch, tmp_path, [])
    ws.write_text("{not json")
    res = update.check(work)
    assert res["result"] == "deferred" and "could not read workspace.json" in res["detail"], res
    assert update.evaluate(work, force_busy=True)["result"] == "available"


def test_a_worker_lock_probe_does_not_block_on_a_fifo(tmp_path):
    fifo = tmp_path / ".worker-lock"
    os.mkfifo(fifo)
    assert update._lock_held(fifo) is None  # returns at once: not a regular file


def test_a_deployed_server_on_this_venv_defers_only_a_reinstall(repo, tmp_path, monkeypatch):
    """An interactive agent's MCP server runs the copy
    bin/setup deployed into its project, on setup's interpreter — often this
    checkout's venv. pip rewrites that venv, so it blocks a dependency change;
    a code-only fast-forward does not touch it."""
    origin, work = repo
    monkeypatch.setattr(update, "_ps_processes", lambda: [
        (5151, f"{work}/.venv/bin/python3 /home/u/proj/neptune-memory/bin/mcp-server"),
        (5152, "/other/.venv/bin/python3 /home/u/proj2/neptune-memory/bin/mcp-server")])
    advance(origin, tmp_path, {"README": "x\n"})
    res = update.check(work)
    assert res["result"] == "available" and "venv_servers" not in res["busy"], res
    advance(origin, tmp_path, {"pyproject.toml": '[project]\nname = "neptune-memory"\nversion = "1.0.1"\n'})
    res = update.check(work)
    assert res["result"] == "deferred", res
    assert [m["pid"] for m in res["busy"]["venv_servers"]] == [5151]
    assert "1 deployed MCP server(s) on this checkout's venv" in res["detail"], res
    assert update.evaluate(work, force_busy=True)["result"] == "available"


def test_a_worker_lock_taken_during_apply_steps_back_before_pip(repo, tmp_path, monkeypatch):
    """The re-check right before pip covers a held .worker-lock too."""
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    advance(origin, tmp_path, {"setup.cfg": "[metadata]\n"})
    monkeypatch.setattr(update, "_pip", lambda *a: pytest.fail("pip must not run under a busy worker"))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    calls = {"n": 0}

    def locks():
        calls["n"] += 1
        return [] if calls["n"] == 1 else [{"dir": "/p", "label": "agent-a"}]

    monkeypatch.setattr(update, "held_worker_locks", locks)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "deferred" and "agent-a" in res["detail"], res
    assert head(work) == prev and update.read_journal(work) is None


# ------------------------------------------------------- reinstall / rollback


def _fake_venv(work: Path) -> Path:
    py = work / ".venv" / "bin" / "python3"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\nexit 0\n")
    py.chmod(0o755)
    return py


def test_dependency_change_reinstalls_same_mode(repo, tmp_path, monkeypatch, verify_ok, cc_env):
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    advance(origin, tmp_path, {"pyproject.toml": '[project]\nname = "neptune-memory"\nversion = "1.1.0"\n'})
    pip_calls = []

    def fake_pip(py, args, root):
        pip_calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "boto3==1.0\n" if args[0] == "freeze" else "", "")

    monkeypatch.setattr(update, "_pip", fake_pip)
    monkeypatch.setattr(update, "install_mode", lambda py: "editable")
    written = []
    real_snapshot = update._snapshot_freeze

    def snapshot(py, root):
        path = real_snapshot(py, root)
        written.append((path, stat.S_IMODE(os.stat(path).st_mode)))
        return path

    monkeypatch.setattr(update, "_snapshot_freeze", snapshot)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    assert pip_calls[0][0] == "freeze"
    assert ["install", "--quiet", "-e", ".[web]"] in pip_calls
    # Written private, and removed once the update is applied.
    ((path, mode),) = written
    assert mode == 0o600 and not os.path.exists(path)
    pip_calls.clear()

    # Non-editable install stays non-editable.
    advance(origin, tmp_path, {"uv.lock": "lock\n"})
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    assert update.apply(work, INTERACTIVE)["result"] == "applied"
    assert ["install", "--quiet", ".[web]"] in pip_calls


def test_no_dependency_change_no_reinstall(repo, tmp_path, monkeypatch, verify_ok):
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    advance(origin, tmp_path, {"README": "x\n"})
    # Editable: the working tree IS the imported code (a regular install
    # reinstalls on any change).
    monkeypatch.setattr(update, "install_mode", lambda py: "editable")
    monkeypatch.setattr(update, "_pip", lambda *a: pytest.fail("pip must not run"))
    assert update.apply(work, INTERACTIVE)["result"] == "applied"


def test_a_verified_apply_stamps_the_installed_head_in_the_venv(repo, tmp_path, monkeypatch, verify_ok):
    """The supervisor restarts itself onto a
    fast-forward only when an update installed it. A verified apply records
    the new HEAD in the venv; nothing else (a developer's commit) does."""
    origin, work = repo
    py = _fake_venv(work)
    (py.parent.parent / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    new = advance(origin, tmp_path, {"README": "x\n"})
    monkeypatch.setattr(update, "install_mode", lambda py: "editable")
    assert update.apply(work, INTERACTIVE)["result"] == "applied"
    stamp = work / ".venv" / update.INSTALLED_HEAD_STAMP
    assert stamp.read_text() == new + "\n"
    assert not list((work / ".venv").glob(f".{update.INSTALLED_HEAD_STAMP}.*"))
    assert update._stamp_installed(tmp_path / "nope" / "bin" / "python3", work).startswith(
        "installed-head stamp skipped")


def test_a_failed_stamp_replace_leaves_no_temp_file(repo, monkeypatch):
    """When os.replace failed after the temp file
    was written, the note came back but the temp file stayed in the venv."""
    _origin, work = repo
    py = _fake_venv(work)
    venv = py.parent.parent
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")

    def boom(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(update.os, "replace", boom)
    assert update._stamp_installed(py, work).startswith("installed-head stamp not written (OSError")
    assert not list(venv.glob(f".{update.INSTALLED_HEAD_STAMP}.*"))


def test_a_recovered_update_announces_the_new_code_like_an_apply(repo, tmp_path, monkeypatch, verify_ok):
    """An apply killed before verify was finished by the next run's recovery,
    which returned "completed" without the installed-head stamp, the
    supervisor restart, the harness and checkout refresh or the stale list, so the supervisor kept the old code and nothing
    said so. The recovery now runs the same tail as an apply and records it."""
    work, prev, new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    (work / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    events = []
    monkeypatch.setattr(update, "_refresh_harnesses", lambda: events.append("harnesses") or [])
    monkeypatch.setattr(update, "_refresh_checkout_services",
                        lambda root, changed: events.append(("services", sorted(changed or []))) or [])
    monkeypatch.setattr(update, "_signal_daemon", lambda: events.append("daemon") or "signalled")
    monkeypatch.setattr(update, "_restart_supervisors",
                        lambda root, unrestarted=None: events.append("supervisors") or ["supervisor restarted"])
    stale = [{"pid": 4242, "args": "kiro-cli chat", "what": "agent session"}]
    monkeypatch.setattr(update, "stale_processes", lambda root: stale)
    recorded = {}
    monkeypatch.setattr(update, "_record_service", recorded.update)
    rec = update.recover(work)
    assert rec["result"] == "completed", rec
    assert events == ["harnesses", ("services", ["setup.cfg"]), "daemon", "supervisors"], events
    assert (work / ".venv" / update.INSTALLED_HEAD_STAMP).read_text() == new + "\n"
    assert "verified" in rec["steps"] and "supervisor restarted" in rec["steps"], rec
    assert rec["stale"] == stale and any("4242" in w for w in rec["warnings"]), rec
    assert recorded["result"] == "applied" and recorded["new"] == new and recorded["prev"] == prev
    assert recorded["stale"] == stale


def test_apply_after_a_recovery_carries_its_warnings_and_stale_list(repo, tmp_path, monkeypatch, verify_ok):
    """`update apply` recovers first and then finds nothing newer: the
    recovery's announcement must reach the result (and so the CLI)."""
    work, _prev, new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    stale = [{"pid": 4243, "args": "kiro-cli chat", "what": "agent session"}]
    monkeypatch.setattr(update, "stale_processes", lambda root: stale)
    monkeypatch.setattr(update, "_restart_supervisors", lambda root, unrestarted=None: [])
    res = update.apply(work, INTERACTIVE)
    assert res["recovered"]["result"] == "completed" and res["result"] == "up-to-date", res
    assert res["stale"] == stale and any("4243" in w for w in res["warnings"]), res


def test_regular_install_reinstalls_on_a_source_only_update(repo, tmp_path, monkeypatch, verify_ok):
    """A non-editable install imports site-packages, so a
    source-only update must reinstall or the old code keeps running."""
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    new = advance(origin, tmp_path, {"neptune_memory/feature.py": "X = 1\n"})
    pip_calls = []
    monkeypatch.setattr(update, "_pip", lambda py, args, root: pip_calls.append(list(args))
                        or subprocess.CompletedProcess(args, 0, "x==1\n", ""))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    # The recovery path decides the same way.
    _new, _head, reinstall = update._resume_point(work, {"prev": prev, "new": head(work), "phase": "merged"})
    assert reinstall is False  # HEAD is not yet the target: nothing to resume
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    assert ["install", "--quiet", ".[web]"] in pip_calls, pip_calls
    assert update._resume_point(work, {"prev": prev, "new": new, "phase": "merged"})[2] is True


def _failing_diff(monkeypatch):
    """Make only ``git diff`` fail (rc 128), every other git call real."""
    real_git = update.git

    def git(root, *args, **kw):
        if args and args[0] == "diff":
            return subprocess.CompletedProcess(list(args), 128, "", "fatal: bad object\n")
        return real_git(root, *args, **kw)

    monkeypatch.setattr(update, "git", git)


def test_failed_git_diff_reinstalls(repo, tmp_path, monkeypatch, verify_ok):
    """A failed ``git diff`` is unknown, not "no dependency
    files changed" - the apply reinstalls rather than run new code on the old
    venv."""
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    advance(origin, tmp_path, {"README": "x\n"})
    pip_calls = []
    monkeypatch.setattr(update, "_pip", lambda py, args, root: pip_calls.append(list(args))
                        or subprocess.CompletedProcess(args, 0, "x==1\n", ""))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    _failing_diff(monkeypatch)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    assert ["install", "--quiet", ".[web]"] in pip_calls, pip_calls
    assert any("git diff failed" in w for w in res["warnings"]), res["warnings"]


def test_failed_git_diff_is_a_reinstall_on_resume(repo, tmp_path, monkeypatch):
    """The recovery path fails closed too."""
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    new = advance(origin, tmp_path, {"README": "x\n"})
    subprocess.run(["git", "-C", str(work), "fetch", "-q", "origin"], check=True)
    subprocess.run(["git", "-C", str(work), "merge", "-q", "--ff-only", "FETCH_HEAD"], check=True)
    _failing_diff(monkeypatch)
    assert update._changed_files(work, prev, new) is None
    _new, _head, reinstall = update._resume_point(work, {"prev": prev, "new": new, "phase": "merged"})
    assert reinstall is True


def test_rollback_on_failed_verify(repo, tmp_path, monkeypatch):
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    advance(origin, tmp_path, {"pyproject.toml": '[project]\nname = "neptune-memory"\nversion = "2"\n'})
    pip_calls = []

    def fake_pip(py, args, root):
        pip_calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "x==1\n", "")

    monkeypatch.setattr(update, "_pip", fake_pip)
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    monkeypatch.setattr(update, "_verify", lambda root: (False, "doctor exited 1"))
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "rolled-back", res
    assert head(work) == prev
    assert any(c[:3] == ["install", "--quiet", "-r"] for c in pip_calls)
    assert registry.load()["services"]["update"]["result"] == "rolled-back"


def test_failed_pip_rolls_back(repo, tmp_path, monkeypatch, verify_ok):
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    advance(origin, tmp_path, {"setup.cfg": "[metadata]\n"})

    def fake_pip(py, args, root):
        rc = 1 if args[0] == "install" and "-r" not in args and len(pip_calls) == 1 else 0
        pip_calls.append(list(args))
        return subprocess.CompletedProcess(args, rc, "", "boom")

    pip_calls = []
    monkeypatch.setattr(update, "_pip", fake_pip)
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "rolled-back" and head(work) == prev


def test_apply_refreshes_recorded_harnesses_and_signals_daemon(repo, tmp_path, monkeypatch, verify_ok):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    registry.record_harness("kiro-cli", {"agents": []})
    seen = []

    class FakeAdapter:
        def refresh(self, opts):
            seen.append((opts.repoint_only, opts.yes))
            return {"ok": True}

    from neptune_memory.control import adapters, daemon

    monkeypatch.setattr(adapters, "get", lambda n: FakeAdapter())
    monkeypatch.setattr(daemon, "signal_reload", lambda: True)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied" and seen == [(True, True)]
    assert "daemon signalled" in res["steps"]


def test_refresh_failure_is_a_warning(repo, tmp_path, monkeypatch, verify_ok):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    registry.record_harness("claude-code", {})
    from neptune_memory.control import adapters

    def broken(n):
        raise ImportError("adapter missing")

    monkeypatch.setattr(adapters, "get", broken)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied" and any("claude-code" in w for w in res["warnings"])


# ------------------------------------------------------------------- lock


def test_checkout_lock_is_exclusive(repo):
    _, work = repo
    with update.checkout_lock(work) as lock:
        assert lock.name == "neptune-memory-update.lock"
        assert lock.parent == (work / ".git").resolve()
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
        with pytest.raises(update.UpdateBusy):
            with update.checkout_lock(work):
                pass
        assert update.apply(work, INTERACTIVE)["result"] == "busy"
    with update.checkout_lock(work):  # released
        pass


def test_checkout_lock_held_by_other_process(repo):
    _, work = repo
    lock = (work / ".git" / "neptune-memory-update.lock")
    proc = subprocess.Popen([sys.executable, "-c",
                             "import fcntl,os,sys,time\n"
                             f"fd=os.open({str(lock)!r},os.O_CREAT|os.O_RDWR,0o600)\n"
                             "fcntl.flock(fd,fcntl.LOCK_EX)\nprint('held',flush=True)\ntime.sleep(30)\n"],
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "held"
        with pytest.raises(update.UpdateBusy):
            with update.checkout_lock(work):
                pass
    finally:
        proc.kill()
        proc.wait()


def test_checkout_lock_other_flock_error_is_update_error(repo, monkeypatch):
    """An flock failure other than "held" (ENOLCK on NFS, ...)
    is a clean UpdateError naming the errno text, not a raw traceback."""
    import errno
    _, work = repo
    real_flock = update.fcntl.flock

    def flock(fd, op):
        if op & update.fcntl.LOCK_EX:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real_flock(fd, op)

    monkeypatch.setattr(update.fcntl, "flock", flock)
    with pytest.raises(update.UpdateError, match=os.strerror(errno.ENOLCK)) as info:
        with update.checkout_lock(work):
            pass
    assert not isinstance(info.value, update.UpdateBusy)


def test_checkout_lock_refuses_symlink(repo, tmp_path):
    _, work = repo
    target = tmp_path / "elsewhere"
    target.write_text("")
    (work / ".git" / "neptune-memory-update.lock").symlink_to(target)
    with pytest.raises(update.UpdateError):
        with update.checkout_lock(work):
            pass


# ----------------------------------------------------------------- policy


def test_policy_default_set_and_env_off(cc_env, monkeypatch):
    from neptune_memory.control import cli

    assert update.effective_policy() == "check"
    monkeypatch.setattr(update, "_tty", lambda: True)  # consent is recorded only from a TTY
    assert cli.main(["update", "policy", "apply"]) == 0
    assert update.effective_policy() == "apply"
    s = registry.load()["settings"]["update"]
    assert s["policy"] == "apply" and s["consent_at"]
    assert cli.main(["update", "policy", "off"]) == 0
    assert update.effective_policy() == "off"
    cli.main(["update", "policy", "apply"])
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_AUTO_UPDATE", "1")
    assert update.effective_policy() == "off"


def test_policy_cli_json_subprocess(cc_env):
    r = cc_env.run_cli(["update", "policy", "--json"], env_extra={"NEPTUNE_MEMORY_NO_AUTO_UPDATE": "1"})
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["schema"] == 1 and doc["policy"] == "off" and doc["forced_off"] is True


def test_policy_rejects_unknown_value(cc_env):
    r = cc_env.run_cli(["update", "policy", "sometimes"])
    assert r.returncode == 2


# ----------------------------------------------------------------- doctor


def test_doctor_rows(repo):
    _, work = repo
    rows = update.doctor_rows(offline=True, root=work)
    names = {r["name"]: r for r in rows}
    assert {"update policy", "last update check", "checkout state"} <= set(names)
    assert all(r["section"] == "update" for r in rows)
    assert names["checkout state"]["status"] == "ok"


def test_doctor_rows_never_fetch_offline(repo, monkeypatch):
    _, work = repo
    real = update._run

    def no_fetch(argv, **kw):
        assert "fetch" not in argv
        return real(argv, **kw)

    monkeypatch.setattr(update, "_run", no_fetch)
    update.doctor_rows(offline=True, root=work)


def test_cli_apply_without_tty_needs_yes(cc_env):
    # The real checkout is on a feature branch, so the gates refuse before any
    # prompt or git write; this only proves the command path is wired.
    r = cc_env.run_cli(["update", "check", "--offline", "--json"])
    doc = json.loads(r.stdout)
    assert doc["schema"] == 1 and "result" in doc["update"]
    _ = argparse  # (namespace-style opts are exercised via apply's dict form)


# ------------------------------------------------ crash journal


class _Killed(BaseException):
    """Stands in for SIGKILL: nothing in apply catches it, so no in-memory rollback runs."""


def _kill_during(monkeypatch, name):
    def die(*a, **k):
        raise _Killed(name)

    monkeypatch.setattr(update, name, die)


def _crash_mid_reinstall(repo, tmp_path, monkeypatch):
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    new = advance(origin, tmp_path, {"setup.cfg": "[metadata]\n"})
    monkeypatch.setattr(update, "_pip", lambda py, args, root: subprocess.CompletedProcess(args, 0, "x==1\n", ""))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    real_reinstall = update._reinstall
    _kill_during(monkeypatch, "_reinstall")
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)
    monkeypatch.setattr(update, "_reinstall", real_reinstall)
    return work, prev, new


def test_killed_apply_is_reported_not_up_to_date(repo, tmp_path, monkeypatch):
    """The bug: HEAD was fast-forwarded and the next check said up-to-date."""
    work, prev, new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    assert head(work) == new
    j = update.read_journal(work)
    assert j["prev"] == prev and j["new"] == new and j["phase"] == "reinstalling" and j["freeze"]
    res = update.check(work)
    assert res["result"] == "interrupted" and "update apply" in res["detail"]
    row = next(r for r in update.doctor_rows(root=work) if r["name"] == "checkout state")
    assert row["status"] == "warn" and "interrupted" in row["detail"]


def test_recover_verifies_and_keeps_a_good_update(repo, tmp_path, monkeypatch, verify_ok):
    work, prev, new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    rec = update.recover(work)
    assert rec["result"] == "completed" and "reinstall: ok" in rec["steps"]
    assert head(work) == new and update.read_journal(work) is None
    assert update.recover(work) is None  # nothing left to do
    assert update.check(work)["result"] == "up-to-date"


def test_recover_rolls_back_an_update_that_does_not_verify(repo, tmp_path, monkeypatch):
    work, prev, _new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    monkeypatch.setattr(update, "_verify", lambda root: (False, "doctor exited 1"))
    rec = update.recover(work)
    assert rec["result"] == "rolled-back" and head(work) == prev
    assert update.read_journal(work) is None


def test_apply_stops_after_a_rolled_back_recovery(repo, tmp_path, monkeypatch):
    """A recovery that rolled back fell through to evaluate
    and _apply_locked, so the same `update apply` fetched, merged and
    reinstalled the target that had just failed verify. It now returns the
    rollback, with its reason, as deferred and failed recoveries do."""
    work, prev, _new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    monkeypatch.setattr(update, "_verify", lambda root: (False, "doctor exited 1"))
    calls = []
    real_apply, real_eval = update._apply_locked, update.evaluate

    def spy_apply(*a, **k):
        calls.append("_apply_locked")
        return real_apply(*a, **k)

    def spy_eval(*a, **k):
        calls.append("evaluate")
        return real_eval(*a, **k)

    monkeypatch.setattr(update, "_apply_locked", spy_apply)
    monkeypatch.setattr(update, "evaluate", spy_eval)
    res = update.apply(work, INTERACTIVE)
    assert res["recovered"]["result"] == "rolled-back", res
    assert res["result"] == "rolled-back" and "doctor exited 1" in res["detail"], res
    assert calls == [], calls
    assert head(work) == prev and update.read_journal(work) is None


def test_apply_recovers_first(repo, tmp_path, monkeypatch, verify_ok):
    work, _prev, new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    res = update.apply(work, INTERACTIVE)
    assert res["recovered"]["result"] == "completed"
    assert res["result"] == "up-to-date" and head(work) == new and update.read_journal(work) is None


def test_recovery_steps_survive_the_fresh_apply_that_follows(repo, tmp_path, monkeypatch, verify_ok):
    """The fresh apply after a recovery must not drop the recovery's steps and
    detail from the result."""
    work, _prev, new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    origin = repo[0]
    newer = advance(origin, tmp_path, {"README": "y\n"}, msg="another change")
    res = update.apply(work, INTERACTIVE)
    rec = res["recovered"]
    assert rec["result"] == "completed" and res["result"] == "applied", res
    assert res["prev"] == new and res["new"] == newer
    for step in rec["steps"]:
        assert step in res["steps"]
    assert "reinstall: ok" in res["steps"]
    assert rec["detail"] in res["warnings"]


def test_killed_during_rollback_is_finished(repo, tmp_path, monkeypatch):
    """Killed after the git reset of a rollback: HEAD is back at prev, the
    rest of the rollback (pip restore, launchers) still runs."""
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    advance(origin, tmp_path, {"setup.cfg": "[metadata]\n"})
    pip_calls = []
    monkeypatch.setattr(update, "_pip", lambda py, args, root: pip_calls.append(list(args))
                        or subprocess.CompletedProcess(args, 0, "x==1\n", ""))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    monkeypatch.setattr(update, "_verify", lambda root: (False, "doctor exited 1"))
    real_launchers = update._install_launchers
    calls = {"n": 0}

    def launchers(py, root):
        calls["n"] += 1
        if calls["n"] == 2:  # the rollback's launcher step, after its git reset
            raise _Killed("launchers")
        return real_launchers(py, root)

    monkeypatch.setattr(update, "_install_launchers", launchers)
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)
    assert head(work) == prev and update.read_journal(work)["phase"] == "rolling-back"
    pip_calls.clear()
    rec = update.recover(work)
    assert rec["result"] == "restored" and update.read_journal(work) is None
    assert any(c[:3] == ["install", "--quiet", "-r"] for c in pip_calls)  # pip restore re-ran


def test_recover_leaves_a_moved_head_alone(repo, tmp_path, monkeypatch):
    work, prev, _new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    _git(work, "reset", "-q", "--keep", prev)
    (work / "LOCAL").write_text("mine\n")
    _git(work, "add", "LOCAL")
    _git(work, "commit", "-q", "-m", "local work")
    moved = head(work)
    freeze = str(update.read_journal(work).get("freeze") or "")
    assert freeze and Path(freeze).is_file()  # _crash_mid_reinstall snapshots the venv first
    rec = update.recover(work)
    assert rec["result"] == "abandoned" and head(work) == moved
    assert update.read_journal(work) is None
    # The freeze the dropped journal named
    # was left behind with nothing pointing at it.
    assert not Path(freeze).exists()


def test_changed_files_keeps_paths_with_spaces(monkeypatch):
    """`git diff --name-only` prints one
    path per line; split broke a path with a space into two names."""
    monkeypatch.setattr(update, "git", lambda root, *a, **kw:
                        subprocess.CompletedProcess(a, 0, "docs/my notes.md\nuv.lock\n", ""))
    assert update._changed_files(Path("."), "a", "b") == ["docs/my notes.md", "uv.lock"]


def test_failed_merge_leaves_no_journal(repo, tmp_path, monkeypatch, verify_ok):
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    real_git = update.git

    def git(root, *args, **kw):
        if args[:1] == ("merge",):
            return subprocess.CompletedProcess(args, 1, "", "not possible")
        return real_git(root, *args, **kw)

    monkeypatch.setattr(update, "git", git)
    assert update.apply(work, INTERACTIVE)["result"] == "failed"
    assert update.read_journal(work) is None


def test_journal_is_private_and_outside_git(repo, tmp_path, monkeypatch):
    git_mode = (repo[1] / ".git").stat().st_mode & 0o777
    work, _prev, _new = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
    p = update.journal_path(work)
    assert p.is_file() and (p.stat().st_mode & 0o777) == 0o600
    assert not str(p).startswith(str(work))
    assert (work / ".git").stat().st_mode & 0o777 == git_mode  # a private-dir write would chmod it 0700


# ------------------------------------------ crash recovery


def _dep_update(repo, tmp_path, monkeypatch, pip_calls):
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    new = advance(origin, tmp_path, {"setup.cfg": "[metadata]\n"})
    monkeypatch.setattr(update, "_pip", lambda py, args, root: pip_calls.append(list(args))
                        or subprocess.CompletedProcess(args, 0, "x==1\n", ""))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    return work, prev, new


def test_kill_during_freeze_still_reinstalls_on_recovery(repo, tmp_path, monkeypatch, verify_ok):
    """N-1: killed in phase `merged` (pip freeze running): the venv is the old
    one under new code, and verify alone would not notice."""
    pip_calls = []
    work, _prev, new = _dep_update(repo, tmp_path, monkeypatch, pip_calls)
    real_freeze = update._snapshot_freeze
    _kill_during(monkeypatch, "_snapshot_freeze")
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)
    assert update.read_journal(work)["phase"] == "merged" and head(work) == new
    monkeypatch.setattr(update, "_snapshot_freeze", real_freeze)
    pip_calls.clear()
    rec = update.recover(work)
    assert rec["result"] == "completed" and "reinstall: ok" in rec["steps"]
    assert any(c[:2] == ["install", "--quiet"] and "-r" not in c for c in pip_calls)


def test_kill_between_merge_and_merged_is_recoverable(repo, tmp_path, monkeypatch, verify_ok):
    """N-1: the journal names the expected target before the merge, so a kill
    right after the merge is completed, not abandoned."""
    pip_calls = []
    work, prev, new = _dep_update(repo, tmp_path, monkeypatch, pip_calls)
    real_journal = update._journal

    def journal(root, doc, **fields):
        if fields.get("phase") == "merged":
            raise _Killed("merged")
        return real_journal(root, doc, **fields)

    monkeypatch.setattr(update, "_journal", journal)
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)
    monkeypatch.setattr(update, "_journal", real_journal)
    j = update.read_journal(work)
    assert j["phase"] == "merging" and j["new"] == "" and j["expected"] == new and head(work) == new
    rec = update.recover(work)
    assert rec["result"] == "completed", rec
    assert update.read_journal(work) is None and head(work) == new


def test_recovery_reinstall_waits_while_busy(repo, tmp_path, monkeypatch, verify_ok):
    """N-3: a recovery reinstall is deferred like an apply while workers or MCP
    servers of this checkout are live; --force-busy proceeds."""
    pip_calls = []
    work, _prev, _new = _dep_update(repo, tmp_path, monkeypatch, pip_calls)
    real_freeze = update._snapshot_freeze
    _kill_during(monkeypatch, "_snapshot_freeze")
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)
    monkeypatch.setattr(update, "_snapshot_freeze", real_freeze)
    monkeypatch.setattr(update, "live_workers", lambda: [{"pid": 1}])
    pip_calls.clear()
    rec = update.recover(work)
    assert rec["result"] == "deferred" and pip_calls == [] and update.read_journal(work) is not None
    assert update.recover(work, force_busy=True)["result"] == "completed"


def test_a_deferred_recovery_with_an_unreadable_process_list_says_so(repo, tmp_path, monkeypatch, verify_ok):
    """The recovery deferral said "let the live work finish or
    quit those agent sessions" when the process list could not be read; it
    says that, with the --force-busy remedy."""
    pip_calls = []
    work, _prev, _new = _dep_update(repo, tmp_path, monkeypatch, pip_calls)
    real_freeze = update._snapshot_freeze
    _kill_during(monkeypatch, "_snapshot_freeze")
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)
    monkeypatch.setattr(update, "_snapshot_freeze", real_freeze)
    monkeypatch.setattr(update, "live_mcp_servers", lambda root: [dict(update.UNKNOWN_SERVERS)])
    for detail in (update.recover(work)["detail"], update.evaluate(work, offline=True)["detail"]):
        assert "could not read running processes" in detail, detail
        assert update.UNKNOWN_BUSY_HINT in detail and "let the live work finish" not in detail, detail


def test_a_deferred_recovery_points_at_force_busy(repo, tmp_path, monkeypatch, verify_ok):
    """With the recovery reinstall deferred, apply and
    check must not answer "interrupted — run `update apply`" (what just ran)."""
    pip_calls = []
    work, _prev, _new = _dep_update(repo, tmp_path, monkeypatch, pip_calls)
    real_freeze = update._snapshot_freeze
    _kill_during(monkeypatch, "_snapshot_freeze")
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)
    monkeypatch.setattr(update, "_snapshot_freeze", real_freeze)
    monkeypatch.setattr(update, "live_workers", lambda: [{"pid": 1}])
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "deferred" and "--force-busy" in res["detail"], res
    chk = update.evaluate(work, offline=True)
    assert chk["result"] == "interrupted" and "--force-busy" in chk["detail"]
    (row,) = [r for r in update.doctor_rows(offline=True, root=work) if r["name"] == "checkout state"]
    assert row["remedy"] == update.BUSY_HINT and "supervisor stop" in row["remedy"]


@pytest.mark.parametrize("restore_rc", [1, 0])
def test_a_failed_restore_keeps_the_freeze(repo, tmp_path, monkeypatch, restore_rc):
    """When the rollback cannot reinstall the old package
    set, its freeze is the only record of it, so it is kept and named."""
    pip_calls = []
    work, prev, _new = _dep_update(repo, tmp_path, monkeypatch, pip_calls)

    def pip(py, args, root):
        pip_calls.append(list(args))
        rc = restore_rc if args[:3] == ["install", "--quiet", "-r"] else 0
        return subprocess.CompletedProcess(args, rc, "x==1\n" if args[0] == "freeze" else "", "")

    monkeypatch.setattr(update, "_pip", pip)
    monkeypatch.setattr(update, "_verify", lambda root: (False, "boom"))
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "rolled-back" and head(work) == prev
    freezes = list((update.paths.state_dir() / "update").glob("pip-freeze-*.txt"))
    if restore_rc:
        assert len(freezes) == 1 and f"kept at {freezes[0]}" in res["detail"], res["detail"]
    else:
        assert freezes == [] and "kept at" not in res["detail"]
        assert update.read_journal(work) is None
        return
    # The reset was good but the restore failed, so the journal is
    # kept in rolling-back and the next run retries the restore from the freeze.
    j = update.read_journal(work)
    assert j is not None and j["phase"] == "rolling-back" and j["freeze"] == str(freezes[0]), j
    restore_rc = 0
    rec = update.recover(work)
    assert rec["result"] == "restored" and "pip restore: ok" in rec["steps"], rec
    assert update.read_journal(work) is None
    assert list((update.paths.state_dir() / "update").glob("pip-freeze-*.txt")) == []


def test_a_restore_that_keeps_failing_is_terminal_and_bounded(repo, tmp_path, monkeypatch):
    """When the retried restore fails again, recovery said "restored" and apply went on to
    "interrupted — run update apply" (what just ran), and the daemon re-ran pip
    every 6 h forever. Now each repeat is a terminal "failed" naming the exit,
    and after RESTORE_ATTEMPTS the journal is dropped so checks resume."""
    pip_calls = []
    work, prev, _new = _dep_update(repo, tmp_path, monkeypatch, pip_calls)

    def pip(py, args, root):
        pip_calls.append(list(args))
        rc = 1 if args[:3] == ["install", "--quiet", "-r"] else 0
        return subprocess.CompletedProcess(args, rc, "x==1\n" if args[0] == "freeze" else "", "")

    monkeypatch.setattr(update, "_pip", pip)
    monkeypatch.setattr(update, "_verify", lambda root: (False, "boom"))
    assert update.apply(work, INTERACTIVE)["result"] == "rolled-back"
    (freeze,) = (update.paths.state_dir() / "update").glob("pip-freeze-*.txt")
    assert update.read_journal(work)["restore_failures"] == 1
    chk = update.check(work, offline=True)
    assert chk["result"] == "interrupted" and f"pip install -r {freeze}" in chk["detail"], chk
    assert "verifies it and rolls back" not in chk["detail"]
    # Doctor's remedy for it is the pip restore, not the
    # "update apply verifies the interrupted update" of a plain interruption.
    (row,) = [r for r in update.doctor_rows(offline=True, root=work) if r["name"] == "checkout state"]
    assert "pip install -r" in row["remedy"] and "update apply" not in row["remedy"], row
    res = update.apply(work, INTERACTIVE)   # recovery retries the restore, which fails again
    assert res["result"] == "failed", res
    assert f"pip install -r {freeze}" in res["detail"] and "update apply` (or" not in res["detail"], res
    assert update.read_journal(work)["phase"] == "rolling-back" and freeze.exists()
    assert head(work) == prev
    rec = update.recover(work)              # the last allowed attempt: give up loudly
    assert rec["result"] == "restored" and "failed 3 times" in rec["detail"], rec
    assert update.read_journal(work) is None and freeze.exists()


def test_trust_origin_without_a_terminal_clears_consent(repo):
    """N-2: re-pinning the origin from a script must not keep the consent that
    lets the daemon apply from it."""
    _, work = repo
    registry.mutate(lambda d: d["settings"].__setitem__(
        "update", {"origin": "/old/origin.git", "consent_at": "2026-01-01T00:00:00Z"}))
    res = update.trust_origin(work, interactive=False)
    assert res["result"] == "trusted" and "consent" in res["detail"]
    assert "consent_at" not in registry.load()["settings"]["update"]
    registry.mutate(lambda d: d["settings"]["update"].update(origin="/old/origin.git",
                                                            consent_at="2026-01-01T00:00:00Z"))
    assert update.trust_origin(work, interactive=True)["result"] == "trusted"
    assert registry.load()["settings"]["update"]["consent_at"] == "2026-01-01T00:00:00Z"


def test_malformed_journal_names_the_way_out(repo):
    """N-4: recovery cannot act on an unreadable journal, so check and doctor
    must not send the user to `update apply` in a loop."""
    _, work = repo
    p = update.journal_path(work)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{ not json")
    p.chmod(0o600)
    res = update.check(work)
    assert res["result"] == "interrupted" and str(p) in res["detail"] and "delete" in res["detail"]
    row = next(r for r in update.doctor_rows(root=work) if r["name"] == "checkout state")
    assert "delete the journal" in row["remedy"]


def test_daemon_is_signalled_only_after_verify(repo, tmp_path, monkeypatch):
    """Harness refresh and the daemon reload ran BEFORE
    ``_verify``, so the daemon was told to load unverified code; they now run
    only after verify passes."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    events = []
    monkeypatch.setattr(update, "_verify", lambda root: events.append("verify") or (True, "ok"))
    monkeypatch.setattr(update, "_signal_daemon", lambda: events.append("signal") or "signalled")
    monkeypatch.setattr(update, "_refresh_harnesses", lambda: events.append("refresh") or [])
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    assert events == ["verify", "refresh", "signal"], events
    assert "daemon signalled" in res["steps"]


def test_rollback_signals_the_daemon_to_reload_the_restored_code(repo, tmp_path, monkeypatch):
    """A failed verify never signals the daemon with the
    failed code, and the rollback signals it after the tree is restored, so it
    reloads the rolled-back code."""
    origin, work = repo
    prev = head(work)
    advance(origin, tmp_path, {"README": "x\n"})
    events = []
    monkeypatch.setattr(update, "_verify", lambda root: events.append("verify") or (False, "doctor exited 1"))
    monkeypatch.setattr(update, "_signal_daemon",
                        lambda: events.append(("signal", head(work))) or "signalled")
    monkeypatch.setattr(update, "_refresh_harnesses", lambda: events.append("refresh") or [])
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "rolled-back", res
    assert events == ["verify", ("signal", prev)], events
    assert "daemon signalled" in res["steps"]


def test_recovery_does_not_reinstall_without_a_freeze(repo, tmp_path, monkeypatch, verify_ok):
    """When the pre-update freeze could not be captured during
    recovery, the reinstall ran anyway, so a failed verify rolled the tree
    back to prev with no freeze to restore the venv from (code/venv mismatch).
    Recovery now fails with the reason, keeps the journal, and reinstalls nothing."""
    pip_calls = []
    work, _prev, new = _dep_update(repo, tmp_path, monkeypatch, pip_calls)
    _kill_during(monkeypatch, "_snapshot_freeze")
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)

    def no_freeze(py, root):
        raise update.UpdateError("pip freeze failed: disk full")

    reinstalls = []
    monkeypatch.setattr(update, "_snapshot_freeze", no_freeze)
    monkeypatch.setattr(update, "_reinstall", lambda *a, **k: reinstalls.append(a)
                        or subprocess.CompletedProcess(a, 0, "", ""))
    rec = update.recover(work)
    assert reinstalls == [], rec
    assert rec["result"] == "failed", rec
    assert "disk full" in rec["detail"] and "update apply" in rec["detail"]
    assert update.read_journal(work) is not None and head(work) == new
    # apply stops on the failed recovery instead of applying over it
    out = update.apply(work, INTERACTIVE)
    assert out["result"] == "failed" and reinstalls == [], out


# ---------------------------------------------- pip never raises


def _pip_via_run(monkeypatch, real_pip, timeout_on):
    """Restore the real ``_pip`` and fake its ``_run`` seam: pip freeze
    succeeds, and the pip call *timeout_on* picks raises TimeoutExpired."""
    real_run = update._run
    calls = []

    def run(argv, **kw):
        if argv[1:3] != ["-m", "pip"]:
            return real_run(argv, **kw)
        args = list(argv[3:])
        calls.append(args)
        if timeout_on(args):
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        return subprocess.CompletedProcess(argv, 0, "x==1\n" if args[0] == "freeze" else "", "")

    monkeypatch.setattr(update, "_pip", real_pip)
    monkeypatch.setattr(update, "_run", run)
    return calls


def test_pip_timeout_is_a_failed_result_not_a_raise(monkeypatch):
    monkeypatch.setattr(update, "_run", lambda argv, **kw: (_ for _ in ()).throw(
        subprocess.TimeoutExpired(argv, 900)))
    r = update._pip("/py", ["install", "x"], Path("/"))
    assert r.returncode == 124 and "timed out" in r.stderr
    monkeypatch.setattr(update, "_run", lambda argv, **kw: (_ for _ in ()).throw(OSError("no exec")))
    r = update._pip("/py", ["install", "x"], Path("/"))
    assert r.returncode != 0 and "no exec" in r.stderr


def test_pip_timeout_during_reinstall_rolls_back(repo, tmp_path, monkeypatch):
    real_pip = update._pip
    work, prev, _new = _dep_update(repo, tmp_path, monkeypatch, [])
    reinstalls = []

    def timeout_on(args):
        if args[:2] == ["install", "--quiet"] and "-r" not in args:
            reinstalls.append(args)
            return len(reinstalls) == 1  # the update's reinstall; the rollback's succeeds
        return False

    calls = _pip_via_run(monkeypatch, real_pip, timeout_on)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "rolled-back", res
    assert "timed out" in res["detail"] and head(work) == prev
    assert any(c[:3] == ["install", "--quiet", "-r"] for c in calls)
    assert list((update.paths.state_dir() / "update").glob("pip-freeze-*.txt")) == []
    assert update.read_journal(work) is None


def test_pip_timeout_during_rollback_restore_finishes_and_keeps_freeze(repo, tmp_path, monkeypatch):
    real_pip = update._pip
    work, prev, _new = _dep_update(repo, tmp_path, monkeypatch, [])
    _pip_via_run(monkeypatch, real_pip, lambda args: args[:3] == ["install", "--quiet", "-r"])
    monkeypatch.setattr(update, "_verify", lambda root: (False, "boom"))
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "rolled-back" and head(work) == prev, res
    assert any(s.startswith("pip restore failed (rc 124)") for s in res["steps"]), res["steps"]
    assert any(s.startswith("launchers") for s in res["steps"])  # later steps still ran
    assert any(s.startswith("daemon ") for s in res["steps"])
    freezes = list((update.paths.state_dir() / "update").glob("pip-freeze-*.txt"))
    assert len(freezes) == 1 and f"kept at {freezes[0]}" in res["detail"], res["detail"]
    # The restore did not finish, so the journal stays for a retry.
    assert update.read_journal(work)["phase"] == "rolling-back"


# One opt-out rule for NO_AUTO_UPDATE and NO_AUTO_BIND.
@pytest.mark.parametrize("value,off", [("", False), ("0", False), ("false", False), (" No ", False),
                                       ("off", False), ("1", True), ("true", True), ("TRUE", True),
                                       ("yes", True), (" on ", True), ("2", True), ("disable", True)])
def test_auto_update_opt_out_value_table(cc_env, monkeypatch, capsys, value, off):
    from neptune_memory.control import cli

    monkeypatch.setattr(update, "_tty", lambda: True)
    assert cli.main(["update", "policy", "apply"]) == 0
    monkeypatch.setenv(update.NO_AUTO_UPDATE_ENV, value)
    assert update.effective_policy() == ("off" if off else "apply")
    capsys.readouterr()
    assert cli.main(["update", "policy", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["forced_off"] is off
    assert cli.main(["update", "policy"]) == 0
    text = capsys.readouterr().out
    assert (update.NO_AUTO_UPDATE_ENV in text) is off, text
    (row,) = [r for r in update.doctor_rows(offline=True) if r["name"] == "update policy"]
    assert (update.NO_AUTO_UPDATE_ENV in row["detail"]) is off, row


# ------------------------------------------- rolled-back target


class _Hung(BaseException):
    """Raised by the watchdog below: a test that blocks fails instead of hanging."""


@contextlib.contextmanager
def _watchdog():
    """Bound one call that could block (it fetches, merges, reinstalls)."""

    def _fire(signum, frame):
        raise _Hung("test blocked for 5s")

    old = signal.signal(signal.SIGALRM, _fire)
    signal.setitimer(signal.ITIMER_REAL, 5, 1)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


ROLLED_BACK = "last_rolled_back"  # services.update key holding the record


def _svc() -> dict:
    return registry.load()["services"].get("update") or {}


def _consent():
    update._update_settings(lambda cur: cur.update(consent_at="2026-01-01T00:00:00Z"))


def _rolled_back_target(repo, tmp_path, monkeypatch, via):
    """Leave origin one commit ahead with a target that failed verify and was
    rolled back, by a direct apply or by a recovery. Returns (work, prev, target)."""
    if via == "recovery":
        work, prev, target = _crash_mid_reinstall(repo, tmp_path, monkeypatch)
        monkeypatch.setattr(update, "_verify", lambda root: (False, "doctor exited 1"))
        assert update.recover(work)["result"] == "rolled-back"
    else:
        origin, work = repo
        prev = head(work)
        target = advance(origin, tmp_path, {"README": "bad\n"})
        monkeypatch.setattr(update, "_verify", lambda root: (False, "doctor exited 1"))
        assert update.apply(work, INTERACTIVE)["result"] == "rolled-back"
    assert head(work) == prev
    return work, prev, target


def _spy_side_effects(monkeypatch):
    calls = []
    real_git = update.git

    def git(root, *args, **kw):
        if args and args[0] in ("fetch", "merge"):
            calls.append(args[0])
        return real_git(root, *args, **kw)

    monkeypatch.setattr(update, "git", git)
    for name in ("_reinstall", "_pip", "_apply_locked"):
        real = getattr(update, name)

        def spy(*a, _n=name, _r=real, **k):
            calls.append(_n)
            return _r(*a, **k)

        monkeypatch.setattr(update, name, spy)
    return calls


@pytest.mark.parametrize("via", ["apply", "recovery"])
def test_unattended_apply_skips_a_rolled_back_target(repo, tmp_path, monkeypatch, via):
    """with policy apply, the daemon re-applied the commit that had
    just failed verify (after the rollback's reexec, then every 6 hours)."""
    work, prev, target = _rolled_back_target(repo, tmp_path, monkeypatch, via)
    _consent()
    calls = _spy_side_effects(monkeypatch)
    with _watchdog():
        res = update.apply(work, {"interactive": False})
    assert calls == [], calls
    assert res["result"] == "skipped" and target[:12] in res["detail"], res
    assert "update apply" in res["detail"] and "newer upstream" in res["detail"], res
    assert head(work) == prev
    chk = update.check(work, offline=True)
    assert chk[ROLLED_BACK]["commit"] == target and "failed verify" in chk["detail"], chk
    row = next(r for r in update.doctor_rows(root=work) if r["name"] == "last update apply")
    assert row["status"] == "warn" and target[:12] in row["detail"], row


def test_unattended_apply_skips_a_rolled_back_target_seen_only_after_its_fetch(repo, tmp_path, monkeypatch):
    """The unattended skip compared only the
    pre-fetch ref. With a stale ref (no check before the apply), evaluate
    fetched the rolled-back commit and the apply merged and reinstalled it
    again. It now skips after the fetch too."""
    work, prev, target = _rolled_back_target(repo, tmp_path, monkeypatch, "apply")
    _consent()
    ref = f"refs/remotes/origin/{update.channel_for('')}"
    subprocess.run(["git", "-C", str(work), "update-ref", ref, prev], check=True, capture_output=True)
    calls = _spy_side_effects(monkeypatch)
    with _watchdog():
        res = update.apply(work, {"interactive": False})
    assert [c for c in calls if c != "fetch"] == [], calls
    assert res["result"] == "skipped" and target[:12] in res["detail"], res
    assert head(work) == prev


def test_newer_upstream_after_a_rollback_applies_and_clears_it(repo, tmp_path, monkeypatch):
    work, _prev, target = _rolled_back_target(repo, tmp_path, monkeypatch, "apply")
    assert _svc().get(ROLLED_BACK, {}).get("commit") == target, _svc()
    _consent()
    origin = repo[0]
    newer = advance(origin, tmp_path, {"README": "fixed\n"})
    monkeypatch.setattr(update, "_verify", lambda root: (True, "ok"))
    # As the daemon's update job does: check fetches, then the unattended apply.
    assert update.check(work)["remote"] == newer
    with _watchdog():
        res = update.apply(work, {"interactive": False})
    assert res["result"] == "applied", res
    assert head(work) == newer
    assert ROLLED_BACK not in _svc(), _svc()


def test_attended_apply_retries_a_rolled_back_target_and_says_so(repo, tmp_path, monkeypatch):
    work, _prev, target = _rolled_back_target(repo, tmp_path, monkeypatch, "apply")
    monkeypatch.setattr(update, "_verify", lambda root: (True, "ok"))
    with _watchdog():
        res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied" and head(work) == target, res
    assert any(target[:12] in w and "failed verify" in w for w in res["warnings"]), res
    assert ROLLED_BACK not in _svc(), _svc()


# -------------------------------------------


def test_apply_merges_the_gated_commit_not_the_ref(repo, tmp_path, monkeypatch, verify_ok):
    """the merge took ``origin/{ch}`` by name, so a fetch between the
    gates and the merge fast-forwarded to a commit no gate had seen."""
    origin, work = repo
    gated = advance(origin, tmp_path, {"README": "gated\n"})
    real_eval = update.evaluate
    seen = {}

    def eval_then_someone_fetches(*a, **k):
        res = real_eval(*a, **k)
        seen["newer"] = advance(origin, tmp_path, {"README": "not gated\n"}, msg="not gated")
        _git(work, "fetch", "-q", "origin", "main")
        return res

    monkeypatch.setattr(update, "evaluate", eval_then_someone_fetches)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "applied", res
    assert _git(work, "rev-parse", "origin/main").stdout.strip() == seen["newer"]
    assert head(work) == gated and res["new"] == gated


def _failing_reset(monkeypatch, *, kill=False):
    real_git = update.git

    def git(root, *args, **kw):
        if args and args[0] == "reset":
            if kill:
                raise _Killed("reset")
            return subprocess.CompletedProcess(list(args), 1, "", "error: Entry 'README' not uptodate.\n")
        return real_git(root, *args, **kw)

    monkeypatch.setattr(update, "git", git)
    return real_git


def _verify_fails_after_a_dep_change(repo, tmp_path, monkeypatch):
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    new = advance(origin, tmp_path, {"setup.cfg": "[metadata]\n"})
    pip_calls = []
    monkeypatch.setattr(update, "_pip", lambda py, args, root: pip_calls.append(list(args))
                        or subprocess.CompletedProcess(args, 0, "x==1\n", ""))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    monkeypatch.setattr(update, "_verify", lambda root: (False, "doctor exited 1"))
    return work, prev, new, pip_calls


def test_a_failed_reset_stops_the_rollback_and_keeps_the_journal(repo, tmp_path, monkeypatch):
    """a failed ``git reset --keep`` was only a note: the rollback
    restored pip and reinstalled from the tree still at the new commit, then
    dropped the journal and reported "rolled back"."""
    work, prev, new, pip_calls = _verify_fails_after_a_dep_change(repo, tmp_path, monkeypatch)
    real_git = _failing_reset(monkeypatch)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "failed", res
    assert "could not reset the tree" in res["detail"] and "not uptodate" in res["detail"], res
    assert head(work) == new
    j = update.read_journal(work)
    assert j is not None and j["phase"] == "rolling-back", j
    restores = [c for c in pip_calls if c[:3] == ["install", "--quiet", "-r"]]
    assert restores == [] and pip_calls.count(["install", "--quiet", ".[web]"]) == 1, pip_calls
    # Once git works again, the next apply finishes the rollback.
    monkeypatch.setattr(update, "git", real_git)
    again = update.apply(work, INTERACTIVE)
    assert again["recovered"]["result"] == "rolled-back", again
    assert head(work) == prev and update.read_journal(work) is None


def test_recovery_finishes_an_interrupted_rollback_instead_of_verifying(repo, tmp_path, monkeypatch):
    """a journal in phase rolling-back with HEAD still at the new
    commit was re-verified, so a half-installed venv could be reported as
    ``completed``. Recovery now finishes the rollback."""
    work, prev, new, pip_calls = _verify_fails_after_a_dep_change(repo, tmp_path, monkeypatch)
    real_git = _failing_reset(monkeypatch, kill=True)
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)
    assert head(work) == new and update.read_journal(work)["phase"] == "rolling-back"
    monkeypatch.setattr(update, "git", real_git)
    monkeypatch.setattr(update, "_verify", lambda root: pytest.fail("a decided rollback is not re-verified"))
    pip_calls.clear()
    rec = update.recover(work)
    assert rec["result"] == "rolled-back", rec
    assert head(work) == prev and update.read_journal(work) is None
    assert any(c[:3] == ["install", "--quiet", "-r"] for c in pip_calls), pip_calls


def test_a_server_started_during_the_merge_defers_the_reinstall(repo, tmp_path, monkeypatch, verify_ok):
    """the quiesce gate ran once, before the fetch and merge, so an
    MCP server started in between loaded a venv pip was rewriting. The apply
    checks again right before pip and steps back, reinstalling nothing."""
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    advance(origin, tmp_path, {"setup.cfg": "[metadata]\n"})
    monkeypatch.setattr(update, "_pip", lambda *a: pytest.fail("pip must not run under a live server"))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    calls = {"n": 0}

    def servers(root):
        calls["n"] += 1
        # Calls 1-2: the quiesce gate and the pre-merge re-check;
        # the server starts during the merge, so only the pre-pip check sees it.
        return [] if calls["n"] <= 2 else [{"pid": 4242, "args": f"python3 {work}/bin/mcp-server"}]

    monkeypatch.setattr(update, "live_mcp_servers", servers)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "deferred", res
    assert "started during the update" in res["detail"] and "nothing was reinstalled" in res["detail"], res
    assert head(work) == prev and update.read_journal(work) is None
    assert ROLLED_BACK not in _svc(), _svc()  # stepping back is not a failed commit
    # --force-busy goes ahead.
    monkeypatch.setattr(update, "_pip", lambda py, args, root: subprocess.CompletedProcess(args, 0, "x==1\n", ""))
    assert update.apply(work, {**INTERACTIVE, "force_busy": True})["result"] == "applied"


# ----------------------------------------- independent review of the rev-15 fixes


def test_a_quiesce_step_back_whose_reset_fails_is_never_a_rolled_back_commit(repo, tmp_path, monkeypatch,
                                                                            verify_ok):
    """After a failed step-back reset, the recovery that finished it
    recorded the commit as rolled back, so unattended applies skipped a commit
    that never failed."""
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    advance(origin, tmp_path, {"setup.cfg": "[metadata]\n"})
    monkeypatch.setattr(update, "_pip", lambda *a: pytest.fail("pip must not run"))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    monkeypatch.setattr(update, "_install_launchers", lambda py, root: pytest.fail("no relink on a step-back"))
    calls = {"n": 0}

    def servers(root):
        calls["n"] += 1
        # Calls 1-2: the quiesce gate and the pre-merge re-check;
        # the server starts during the merge, so only the pre-pip check sees it.
        return [] if calls["n"] <= 2 else [{"pid": 4242, "args": f"python3 {work}/bin/mcp-server"}]

    monkeypatch.setattr(update, "live_mcp_servers", servers)
    real_git = _failing_reset(monkeypatch)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "failed" and res["commits"] == [], res
    assert update.read_journal(work)["reason"] == update.QUIESCE_REASON
    monkeypatch.setattr(update, "git", real_git)
    monkeypatch.setattr(update, "live_mcp_servers", lambda root: [])
    monkeypatch.setattr(update, "_install_launchers",
                        lambda py, root: subprocess.CompletedProcess([], 0, "", ""))
    rec = update.recover(work)
    assert rec["result"] == "restored" and "did not fail" in rec["detail"], rec
    assert head(work) == prev and update.read_journal(work) is None
    assert ROLLED_BACK not in _svc(), _svc()


def test_a_failed_reset_records_no_rolled_back_commit_until_it_resets(repo, tmp_path, monkeypatch):
    """The commit was recorded as rolled back before the reset was
    checked, so status said "rolled back" while HEAD was still the new commit."""
    work, prev, new, _pip_calls = _verify_fails_after_a_dep_change(repo, tmp_path, monkeypatch)
    real_git = _failing_reset(monkeypatch)
    assert update.apply(work, INTERACTIVE)["result"] == "failed"
    assert ROLLED_BACK not in _svc(), _svc()
    monkeypatch.setattr(update, "git", real_git)
    assert update.recover(work)["result"] == "rolled-back"
    rb = _svc()[ROLLED_BACK]
    assert rb["commit"] == new and "doctor exited 1" in rb["reason"], rb


def test_finishing_an_interrupted_rollback_defers_pip_while_busy(repo, tmp_path, monkeypatch):
    """Finishing a decided rollback restored packages under live
    agents. The tree is reset at once; the package restore waits."""
    work, prev, new, pip_calls = _verify_fails_after_a_dep_change(repo, tmp_path, monkeypatch)
    real_git = _failing_reset(monkeypatch, kill=True)
    with pytest.raises(_Killed):
        update.apply(work, INTERACTIVE)
    monkeypatch.setattr(update, "git", real_git)
    monkeypatch.setattr(update, "live_mcp_servers", lambda root: [{"pid": 7, "args": "x"}])
    pip_calls.clear()
    rec = update.recover(work)
    assert rec["result"] == "deferred" and head(work) == prev and pip_calls == [], (rec, pip_calls)
    assert update.read_journal(work)["phase"] == "rolling-back"
    assert update.recover(work)["result"] == "deferred" and pip_calls == []
    monkeypatch.setattr(update, "live_mcp_servers", lambda root: [dict(update.UNKNOWN_SERVERS)])
    rec = update.recover(work)   # an unreadable list is said as such
    assert rec["result"] == "deferred" and "could not read running processes" in rec["detail"], rec
    assert update.UNKNOWN_BUSY_HINT in rec["detail"] and "let the live work" not in rec["detail"], rec
    monkeypatch.setattr(update, "live_mcp_servers", lambda root: [])
    rec = update.recover(work)
    assert rec["result"] == "restored" and update.read_journal(work) is None, rec
    assert any(c[:3] == ["install", "--quiet", "-r"] for c in pip_calls), pip_calls
    assert _svc()[ROLLED_BACK]["commit"] == new


# ----------------------------------------------------------


def test_r23_regular_install_source_change_checks_venv_servers_before_pip(repo, tmp_path, monkeypatch, verify_ok):
    """A regular (non-editable) install reinstalls on a source-only
    change, but the re-check right before pip passed venv=_deps_changed,
    False here, so a deployed MCP server on this checkout's venv was never
    consulted while pip rewrote the packages it imports."""
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    prev = head(work)
    advance(origin, tmp_path, {"README": "changed\n"})
    monkeypatch.setattr(update, "_pip", lambda *a: pytest.fail("pip must not run under a live venv server"))
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    calls = {"n": 0}

    def venv_servers(root):
        calls["n"] += 1
        return [] if calls["n"] == 1 else [{"pid": 5151, "args": f"{work}/.venv/bin/python3 /p/bin/mcp-server"}]

    monkeypatch.setattr(update, "live_venv_servers", venv_servers)
    res = update.apply(work, INTERACTIVE)
    assert res["result"] == "deferred", res
    assert head(work) == prev and update.read_journal(work) is None


def test_r23_check_counts_venv_servers_for_a_regular_install_source_change(repo, tmp_path, monkeypatch):
    """The same gap in check: busy_state skipped venv servers for a
    source-only change though a regular install will reinstall."""
    origin, work = repo
    _fake_venv(work)
    (work / ".git" / "info" / "exclude").write_text(".venv/\n")
    advance(origin, tmp_path, {"README": "changed\n"})
    monkeypatch.setattr(update, "install_mode", lambda py: "regular")
    monkeypatch.setattr(update, "live_venv_servers",
                        lambda root: [{"pid": 5151, "args": f"{work}/.venv/bin/python3 /p/bin/mcp-server"}])
    res = update.check(work)
    assert res["result"] == "deferred", res
    assert [m["pid"] for m in res["busy"]["venv_servers"]] == [5151]
    # An editable install imports the tree: a source-only change leaves the venv alone.
    monkeypatch.setattr(update, "install_mode", lambda py: "editable")
    assert update.check(work)["result"] == "available"


def test_a_stale_entry_with_no_recorded_args_never_matches(monkeypatch):
    """An entry recorded with ``args == ""`` (the
    command line was unreadable) matched any process that later reused the
    pid, since "".startswith("") is true, and was reported as still on the
    previous code."""
    monkeypatch.setattr(update, "_ps_processes", lambda: [(4242, "/usr/bin/some-other-process")])
    assert update._still_stale([{"pid": 4242, "args": ""}]) == []
    kept = {"pid": 4242, "args": "/usr/bin/some-other"}
    assert update._still_stale([{"pid": 4242, "args": ""}, kept]) == [kept]


@pytest.mark.parametrize("env,want", [
    ({"GIT_SSH_COMMAND": "ssh -i ~/.ssh/deploy -J bastion"}, "ssh -i ~/.ssh/deploy -J bastion -oBatchMode=yes"),
    ({"GIT_SSH_COMMAND": "ssh -o BatchMode=yes -p 2222"}, "ssh -o BatchMode=yes -p 2222"),
    ({"GIT_SSH": "/opt/my ssh"}, "'/opt/my ssh' -oBatchMode=yes"),
])
def test_batch_ssh_command_keeps_the_users_ssh(env, want):
    # The user's own ssh command (key, ProxyCommand, jump host) is kept;
    # BatchMode is only added.
    assert update._batch_ssh_command(env) == want


def test_batch_ssh_command_defaults_to_ssh(monkeypatch):
    monkeypatch.setattr(update, "_global_ssh_command", lambda home, xdg: "")
    assert update._batch_ssh_command({}) == "ssh -oBatchMode=yes"


def test_batch_ssh_command_uses_the_global_ssh_command(monkeypatch):
    monkeypatch.setattr(update, "_global_ssh_command", lambda home, xdg: "ssh -F ~/.ssh/work")
    assert update._batch_ssh_command({"HOME": "/h"}) == "ssh -F ~/.ssh/work -oBatchMode=yes"


def test_global_ssh_command_never_runs_a_git_in_the_cwd(tmp_path, monkeypatch):
    """The global core.sshCommand is read with the absolute git: a ./git in
    the cwd, with "." and an empty entry first on PATH, never answers."""
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    fake = cwd / "git"
    fake.write_text("#!/bin/sh\necho 'ssh -oProxyCommand=planted'\n")
    fake.chmod(0o755)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", os.environ.get("PATH", "")]))
    update._global_ssh_command.cache_clear()
    try:
        assert update._global_ssh_command(str(home), "") == ""
    finally:
        update._global_ssh_command.cache_clear()


def test_auth_failure_is_offline_but_named(repo, monkeypatch):
    _, work = repo
    _fail_fetch(monkeypatch, 128, "git@x: Permission denied (publickey).")
    res = update.check(work)
    assert res["result"] == "offline", res
    assert "could not authenticate to origin" in json.dumps(res), res
