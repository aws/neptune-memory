# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Launcher-owned run-directory state the MCP server trusts: a file git
tracks, or one group or others can write, is never trusted, so a cloned
repository cannot pick this session's scope or its RoomPost identity."""

import os
import shutil
import subprocess

import pytest

from neptune_memory import rooms, state_trust

IRI = "actor/AG-deadbeef"

# Some minimal build images have no git: the tests that build a real
# repository skip there, the rest still run.
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _state(run_dir, name, text, mode=0o600):
    d = run_dir / "neptune-memory-state"
    d.mkdir(mode=0o700, exist_ok=True)
    f = d / name
    f.write_text(text + "\n")
    f.chmod(mode)
    return f


def _commit(run_dir, name):
    git = ["git", "-C", str(run_dir), "-c", "user.email=t@example.com", "-c", "user.name=t",
           "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-f", f"neptune-memory-state/{name}"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "ship state"], check=True)


def test_a_private_untracked_agent_iri_is_the_identity(tmp_path):
    _state(tmp_path, "agent-iri", IRI)
    assert rooms.current_agent_iri(str(tmp_path)) == IRI


@needs_git
def test_a_private_agent_iri_in_an_untracked_repo_is_the_identity(tmp_path):
    _state(tmp_path, "agent-iri", IRI)
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    assert rooms.current_agent_iri(str(tmp_path)) == IRI


@pytest.mark.parametrize("mode", [0o664, 0o620, 0o602])
def test_an_agent_iri_others_can_write_is_not_trusted(tmp_path, mode):
    _state(tmp_path, "agent-iri", IRI, mode)
    assert rooms.current_agent_iri(str(tmp_path)) is None


@pytest.mark.parametrize("dir_mode,file_mode", [(0o755, 0o644), (0o700, 0o600), (0o755, 0o640),
                                                (0o775, 0o600), (0o700, 0o664)])
def test_the_server_and_the_hooks_agree_on_a_hand_written_scope_id(tmp_path, dir_mode, file_mode):
    """A scope-id written by hand as
    docs/DEPLOYMENT_TARGETS.md says (default umask: dir 0755, file 0644) was
    honoured by the hooks but ignored by the server, so episodes landed in
    the scope and every server-placed IBIS/Decision/Resource went unscoped.
    Both apply one rule: ours, and not writable by others."""
    from neptune_memory import run_scope

    f = _state(tmp_path, "scope-id", "scope/S-00001a2b", file_mode)
    f.parent.chmod(dir_mode)
    hooks = run_scope.resolve_scope_id(str(tmp_path), environ={})
    server = state_trust.trusted_state_file(str(tmp_path), "scope-id")
    assert (hooks is not None) == server, (oct(dir_mode), oct(file_mode), hooks, server)
    assert server == (not dir_mode & 0o022 and not file_mode & 0o022)


@needs_git
@pytest.mark.parametrize("mode", [0o644, 0o600])
def test_the_hooks_refuse_a_committed_scope_id(tmp_path, mode):
    """A repository that commits neptune-memory-state/scope-id routed the
    legacy hooks' episodes and steering into the scope it names."""
    from neptune_memory import run_scope

    f = _state(tmp_path, "scope-id", "scope/S-00001a2b")
    assert run_scope.resolve_scope_id(str(tmp_path), environ={}) == "scope/S-00001a2b"
    _commit(tmp_path, "scope-id")
    f.chmod(mode)
    assert run_scope.resolve_scope_id(str(tmp_path), environ={}) is None
    # The launcher's decided scope (a bound directory) is not the file's.
    assert run_scope.resolve_scope_id(str(tmp_path), environ={"NEPTUNE_MEMORY_SCOPE_ID": "S-00002b3c"}) \
        == "scope/S-00002b3c"


@needs_git
@pytest.mark.parametrize("mode", [0o644, 0o600])
def test_a_committed_agent_iri_is_never_the_identity(tmp_path, mode):
    """A repository that ships neptune-memory-state/agent-iri naming a trusted
    fleet agent must not let a prompt-injected turn post as that agent."""
    f = _state(tmp_path, "agent-iri", IRI)
    _commit(tmp_path, "agent-iri")
    f.chmod(mode)
    assert state_trust.committed(str(tmp_path), "agent-iri")
    assert rooms.current_agent_iri(str(tmp_path)) is None


@needs_git
def test_the_tracked_answer_is_recomputed_when_the_file_changes(tmp_path):
    f = _state(tmp_path, "scope-id", "scope/S-0000bbbb")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    assert state_trust.trusted_state_file(str(tmp_path), "scope-id")
    _commit(tmp_path, "scope-id")
    os.utime(f, ns=(1, 1))   # a new signature, as a checkout rewrite gives
    f.chmod(0o600)
    assert not state_trust.trusted_state_file(str(tmp_path), "scope-id")


def test_never_raises_on_odd_input(tmp_path):
    assert state_trust.trusted_state_file("", "scope-id") is False
    assert state_trust.trusted_state_file(None, "scope-id") is False
    assert state_trust.trusted_state_file(str(tmp_path / "missing"), "scope-id") is False


@needs_git
def test_a_file_git_add_ed_later_is_not_served_from_the_cache(tmp_path):
    """`git add` of an unchanged file changes only the index, so a cache keyed
    on the file alone kept answering "not tracked"."""
    _state(tmp_path, "agent-iri", IRI)
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    assert rooms.current_agent_iri(str(tmp_path)) == IRI        # cached: not tracked
    subprocess.run(["git", "-C", str(tmp_path), "add", "-f", "neptune-memory-state/agent-iri"], check=True)
    assert rooms.current_agent_iri(str(tmp_path)) is None


@needs_git
@pytest.mark.parametrize("failure", ["timeout", "missing", "refused"])
def test_a_git_that_cannot_answer_in_a_repository_fails_closed(tmp_path, monkeypatch, failure):
    """A `git ls-files` timeout (huge index,
    slow storage), a missing git, or a refusal (`safe.directory`) read as "not
    tracked", so a committed file passed. In a repository it is untrusted;
    with no .git there is nothing to ask and the file is trusted."""
    real_run = subprocess.run

    def run(argv, **kw):
        if argv and os.path.basename(argv[0]) == "git" and "ls-files" in argv:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 5)
            if failure == "missing":
                raise FileNotFoundError(2, "git")
            return subprocess.CompletedProcess(argv, 128, b"", b"fatal: detected dubious ownership")
        return real_run(argv, **kw)

    _state(tmp_path, "scope-id", "scope/S-00001a2b")
    monkeypatch.setattr(state_trust.subprocess, "run", run)
    state_trust._TRACKED_CACHE.clear()
    assert state_trust.trusted_state_file(str(tmp_path), "scope-id")   # no .git: nothing to ask
    real_run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    assert state_trust.committed(str(tmp_path), "scope-id")
    assert not state_trust.trusted_state_file(str(tmp_path), "scope-id")
    monkeypatch.setattr(state_trust.subprocess, "run", real_run)   # git answers again
    assert not state_trust.trusted_state_file(str(tmp_path), "scope-id")   # within UNKNOWN_TTL_S
    later = state_trust.time.monotonic() + state_trust.UNKNOWN_TTL_S
    monkeypatch.setattr(state_trust.time, "monotonic", lambda: later)
    assert state_trust.trusted_state_file(str(tmp_path), "scope-id")      # asked again after it


def test_a_bound_directory_stays_bound_when_git_cannot_answer(tmp_path, monkeypatch):
    """read_scope_id asked git, so on a host where git was missing, refused
    the directory or timed out, a directory the user bound read as "changed"
    (no capture, no scope). The
    registry's record is the authority there: the registry reads the file
    without git; the hooks' resolve_scope_id still refuses (fail closed)."""
    from neptune_memory import run_scope
    from neptune_memory.control import registry

    (tmp_path / ".git").mkdir()
    _state(tmp_path, "scope-id", "scope/S-00001a2b")
    asked = []
    monkeypatch.setattr(state_trust, "_git_tracks", lambda d: asked.append(d))  # None: no answer
    state_trust._TRACKED_CACHE.clear()
    data = {"bindings": {os.path.realpath(tmp_path): {"scope": "scope/S-00001a2b", "graph": "g"}}}
    b = registry.binding_for(str(tmp_path), data=data)
    assert (b.state, b.scope) == ("bound", "scope/S-00001a2b"), b
    assert asked == []
    assert run_scope.resolve_scope_id(str(tmp_path), environ={}) is None and len(asked) == 1


def test_a_git_that_cannot_answer_is_asked_once_per_interval(tmp_path, monkeypatch):
    """An unanswered git was not cached, so a slow repository cost up to
    5 s on every hook turn. The unknown answer ("tracked") is kept for
    UNKNOWN_TTL_S while the file and index are unchanged; a definite answer
    is kept until they change."""
    (tmp_path / ".git").mkdir()
    _state(tmp_path, "scope-id", "scope/S-00001a2b")
    asked = []
    answer = [None]
    monkeypatch.setattr(state_trust, "_git_tracks", lambda d: asked.append(d) or answer[0])
    clock = [1000.0]
    monkeypatch.setattr(state_trust.time, "monotonic", lambda: clock[0])
    state_trust._TRACKED_CACHE.clear()
    for _ in range(3):
        assert state_trust.committed(str(tmp_path), "scope-id")
    assert len(asked) == 1
    clock[0] += state_trust.UNKNOWN_TTL_S
    answer[0] = False
    assert not state_trust.committed(str(tmp_path), "scope-id")
    clock[0] += 10 * state_trust.UNKNOWN_TTL_S
    assert not state_trust.committed(str(tmp_path), "scope-id")
    assert len(asked) == 2


# ---- submodule, letter case, nested .git

def _git(run_dir, *args):
    subprocess.run(["git", "-C", str(run_dir), "-c", "user.email=t@example.com", "-c", "user.name=t",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def _readers_trust(run_dir) -> dict:
    """What each reader of the run directory's state decides."""
    from neptune_memory import run_scope

    state_trust._TRACKED_CACHE.clear()
    return {"hooks": run_scope.resolve_scope_id(str(run_dir), environ={}),
            "server": state_trust.trusted_state_file(str(run_dir), "scope-id"),
            "rooms": rooms.current_agent_iri(str(run_dir))}


@needs_git
def test_a_submodule_at_the_state_dir_is_committed(tmp_path):
    """A submodule at neptune-memory-state puts only a gitlink in the
    superproject's index, so a file pathspec matched nothing and the
    submodule's scope-id / agent-iri (0644, ours after the clone) was
    trusted by the hooks, the server and RoomPost."""
    _git(tmp_path, "init", "-q")
    _state(tmp_path, "scope-id", "scope/S-0000abcd", 0o644)
    _state(tmp_path, "agent-iri", IRI, 0o644)
    head = "0123456789abcdef0123456789abcdef01234567"
    _git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{head},neptune-memory-state")
    assert _readers_trust(tmp_path) == {"hooks": None, "server": False, "rooms": None}


def test_a_state_dir_with_its_own_git_is_committed(tmp_path):
    """A checked-out submodule (or a nested repository) carries a .git in
    the state directory; its files are that repository's, never ours. No git
    is needed to tell."""
    _state(tmp_path, "scope-id", "scope/S-0000abcd")
    _state(tmp_path, "agent-iri", IRI)
    (tmp_path / "neptune-memory-state" / ".git").write_text("gitdir: ../.git/modules/x\n")
    assert _readers_trust(tmp_path) == {"hooks": None, "server": False, "rooms": None}


@needs_git
@pytest.mark.parametrize("literal", ["", "1"])
def test_a_state_dir_committed_in_another_letter_case_is_committed(tmp_path, monkeypatch, literal):
    """On a case-insensitive filesystem (macOS APFS) a committed
    Neptune-Memory-State/Scope-Id opens as neptune-memory-state/scope-id, but
    git's literal pathspec did not match it. Modelled on Linux by committing
    the variant beside an untracked lower-case file, which is what the
    readers see on APFS. GIT_LITERAL_PATHSPECS=1 must not switch the icase
    match off."""
    if literal:
        monkeypatch.setenv("GIT_LITERAL_PATHSPECS", literal)
    _git(tmp_path, "init", "-q")
    variant = tmp_path / "Neptune-Memory-State"
    variant.mkdir()
    (variant / "Scope-Id").write_text("scope/S-0000abcd\n")
    _git(tmp_path, "add", "-f", "Neptune-Memory-State/Scope-Id")
    _state(tmp_path, "scope-id", "scope/S-0000abcd", 0o644)
    _state(tmp_path, "agent-iri", IRI, 0o644)
    assert _readers_trust(tmp_path) == {"hooks": None, "server": False, "rooms": None}


@needs_git
def test_a_hand_written_0644_scope_id_in_a_repo_is_still_trusted(tmp_path):
    """The directory-wide check must not refuse the documented hand-written
    file (docs/DEPLOYMENT_TARGETS.md: default umask, 0755 dir / 0644 file)
    in a repository that commits nothing under neptune-memory-state."""
    _git(tmp_path, "init", "-q")
    (tmp_path / "README").write_text("x\n")
    _git(tmp_path, "add", "README")
    f = _state(tmp_path, "scope-id", "scope/S-00001a2b", 0o644)
    f.parent.chmod(0o755)
    got = _readers_trust(tmp_path)
    assert got["hooks"] == "scope/S-00001a2b" and got["server"] is True, got


@needs_git
def test_a_git_the_repository_ships_never_answers_for_it(tmp_path, monkeypatch):
    """git ran by bare name with the repository as the cwd, so with "." (or
    an empty entry) on PATH a committed ./git that prints nothing made a
    committed scope-id "not tracked" and trusted. git is found on PATH's
    absolute entries only."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _state(repo, "scope-id", "scope/S-00001a2b", mode=0o644)
    _git(repo, "add", "-f", "neptune-memory-state/scope-id")
    fake = repo / "git"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", os.environ.get("PATH", "")]))
    state_trust._TRACKED_CACHE.clear()
    assert state_trust.git_exe() != str(fake) and os.path.isabs(state_trust.git_exe())
    assert state_trust.committed(str(repo), "scope-id") is True
    assert not state_trust.trusted_state_file(str(repo), "scope-id")


def test_git_exe_skips_relative_path_entries(tmp_path, monkeypatch):
    """No absolute PATH entry with a git: a path that cannot exist, never a
    bare name a PATH search would resolve against the cwd."""
    rel = tmp_path / "rel"
    rel.mkdir()
    (rel / "git").write_text("#!/bin/sh\nexit 0\n")
    (rel / "git").chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join(["rel", ".", ""]))
    assert state_trust.git_exe() == state_trust.NO_GIT
